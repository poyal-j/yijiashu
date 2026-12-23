import { onBeforeUnmount, readonly, ref, type Ref } from 'vue'
import type { IScannerControls } from '@zxing/browser'
import type { BrowserMultiFormatReader as BrowserMultiFormatReaderType } from '@zxing/browser'
import type { Result as ZxingResult } from '@zxing/library'

/**
 * 真实摄像头 EAN-13 扫码（本地识别，不上传视频流）。
 *
 * - 优先 BarcodeDetector（支持 ean_13 时）；
 * - 否则按需动态加载 @zxing/browser + @zxing/library 回退；
 * - 后置摄像头（facingMode: environment），不可用时逐级降级；
 * - 同一码停留在取景框内只触发一次；离开取景框后自动解锁、可再次识别；
 * - 弹层打开 / 正在处理时仍跟踪“同一码停留”，但不触发上层回调，避免重复提交；
 * - 权限拒绝、无摄像头、非 HTTPS、浏览器不支持时返回明确中文错误，由界面展示手动输入；
 * - 保底：部分安卓浏览器“声明支持 ean_13 但 detect 不工作/报错”。选中 BarcodeDetector 后：
 *   · 约 5.6 秒内没有成功识别到任何条码（含未触发 onDetect）→ 自动停止 BarcodeDetector 并切换 ZXing；
 *   · `detector.detect` 连续 5 次抛错 → 立即切换 ZXing；
 *   切换时复用同一摄像头流与视频画面，保留同码停留去重状态（不会重复触发 onDetect），
 *   引擎标识变为 zxing 并记录日志；正常 BarcodeDetector 路径一旦成功识别过则不再超时降级。
 */

export type ScannerEngine = 'barcode-detector' | 'zxing' | 'none'
export type ScannerStatus = 'idle' | 'starting' | 'scanning' | 'error'
/** BarcodeDetector 自动回退 ZXing 的原因；null 表示未回退。 */
export type ScannerFallbackReason = 'timeout' | 'errors' | null

export interface ScannerErrorInfo {
  code: string
  title: string
  message: string
  retryable: boolean
}

export interface UseBarcodeScannerOptions {
  videoRef: Ref<HTMLVideoElement | null>
  /** 上层是否允许触发识别（弹层打开、正在提交、会话未就绪时返回 false）。 */
  canEmit: () => boolean
  onDetect: (code: string) => void
}

interface DetectedBarcode {
  rawValue?: string
}

interface BarcodeDetectorInstance {
  detect(source: CanvasImageSource): Promise<DetectedBarcode[]>
}

interface BarcodeDetectorCtor {
  new (options?: { formats?: string[] }): BarcodeDetectorInstance
  getSupportedFormats?: () => Promise<string[]>
}

const DETECT_INTERVAL_MS = 150
const FRAME_RELEASE_MS = 850
const ZXING_RELEASE_MS = 900
/** BarcodeDetector 首轮无任何识别结果的等待上限（约 5–6 秒）→ 自动回退 ZXing。 */
const BDC_FALLBACK_TIMEOUT_MS = 5600
/** detector.detect 连续抛错次数上限 → 立即回退 ZXing。 */
const BDC_MAX_CONSECUTIVE_ERRORS = 5

function getBarcodeDetectorCtor(): BarcodeDetectorCtor | null {
  try {
    const ctor = (window as unknown as { BarcodeDetector?: BarcodeDetectorCtor }).BarcodeDetector
    return typeof ctor === 'function' ? ctor : null
  } catch {
    return null
  }
}

function errorName(err: unknown): string {
  if (err && typeof err === 'object' && 'name' in err) return String((err as { name?: unknown }).name ?? '')
  return ''
}

function mapCameraError(err: unknown, fallbackTitle = '摄像头启动失败'): ScannerErrorInfo {
  const name = errorName(err)
  if (name === 'NotAllowedError' || name === 'PermissionDeniedError' || name === 'SecurityError') {
    return {
      code: 'denied',
      title: '未获得摄像头权限',
      message: '浏览器拒绝了摄像头访问。请在地址栏的站点设置中允许摄像头后重试；也可以直接使用手动输入。',
      retryable: true,
    }
  }
  if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
    return {
      code: 'not-found',
      title: '未检测到可用摄像头',
      message: '当前设备没有可用的摄像头，已自动切换为手动输入。',
      retryable: true,
    }
  }
  if (name === 'NotReadableError' || name === 'TrackStartError') {
    return {
      code: 'busy',
      title: '摄像头暂时不可用',
      message: '摄像头可能被其他应用占用，请关闭占用后重试；也可以直接使用手动输入。',
      retryable: true,
    }
  }
  if (name === 'OverconstrainedError' || name === 'ConstraintNotSatisfiedError') {
    return {
      code: 'constraint',
      title: '摄像头配置不支持',
      message: '当前摄像头不满足扫码取景要求，请重试或使用手动输入。',
      retryable: true,
    }
  }
  return {
    code: 'unknown',
    title: fallbackTitle,
    message: '摄像头启动失败，请检查设备与权限后重试；也可以直接使用手动输入。',
    retryable: true,
  }
}

function waitForVideo(video: HTMLVideoElement): Promise<void> {
  if (video.readyState >= 2 && video.videoWidth > 0) return Promise.resolve()
  return new Promise((resolve) => {
    let settled = false
    const finish = (): void => {
      if (settled) return
      settled = true
      video.removeEventListener('loadedmetadata', finish)
      video.removeEventListener('canplay', finish)
      window.clearTimeout(timer)
      resolve()
    }
    const timer = window.setTimeout(finish, 7000)
    video.addEventListener('loadedmetadata', finish, { once: true })
    video.addEventListener('canplay', finish, { once: true })
  })
}

export function useBarcodeScanner(options: UseBarcodeScannerOptions) {
  const status = ref<ScannerStatus>('idle')
  const error = ref<ScannerErrorInfo | null>(null)
  const engine = ref<ScannerEngine>('none')
  const fallbackReason = ref<ScannerFallbackReason>(null)

  let generation = 0
  let running = false
  let stream: MediaStream | null = null
  let detector: BarcodeDetectorInstance | null = null
  let zxingReader: BrowserMultiFormatReaderType | null = null
  let zxingControls: IScannerControls | null = null
  let loopTimer: number | undefined
  let watchdogTimer: number | undefined
  let detectorLoopToken = 0
  let barcodeDetectorProven = false
  let detectErrors = 0
  let fallbackInProgress = false
  let lockedCode: string | null = null
  let lockedEmitted = false
  let lastSeenAt = 0

  function clearWatchdog(): void {
    if (watchdogTimer) {
      window.clearTimeout(watchdogTimer)
      watchdogTimer = undefined
    }
  }

  function releaseResources(): void {
    running = false
    detectorLoopToken += 1
    clearWatchdog()
    if (loopTimer) {
      window.clearTimeout(loopTimer)
      loopTimer = undefined
    }
    if (zxingControls) {
      try {
        zxingControls.stop()
      } catch {
        /* 忽略停止异常 */
      }
      zxingControls = null
    }
    if (stream) {
      for (const track of stream.getTracks()) {
        try {
          track.stop()
        } catch {
          /* 忽略 */
        }
      }
      stream = null
    }
    const video = options.videoRef.value
    if (video) {
      try {
        video.pause()
      } catch {
        /* 忽略 */
      }
      try {
        video.srcObject = null
      } catch {
        /* 忽略 */
      }
    }
    detector = null
    zxingReader = null
    barcodeDetectorProven = false
    detectErrors = 0
    fallbackInProgress = false
    fallbackReason.value = null
    lockedCode = null
    lockedEmitted = false
    lastSeenAt = 0
  }

  function fail(gen: number, info: ScannerErrorInfo): void {
    if (gen !== generation) return
    releaseResources()
    engine.value = 'none'
    error.value = info
    status.value = 'error'
  }

  function emitIfAllowed(code: string): void {
    let allowed = false
    try {
      allowed = options.canEmit()
    } catch {
      allowed = false
    }
    if (!allowed) return
    lockedEmitted = true
    try {
      options.onDetect(code)
    } catch {
      /* 上层回调异常不影响识别循环 */
    }
  }

  function acceptCode(rawCode: string, now: number): void {
    const code = rawCode.trim()
    if (!code) return
    if (code === lockedCode) {
      lastSeenAt = now
      // 码已进入画面但当时上层尚未就绪（如正在创建会话/上一本仍在提交）：
      // 一旦就绪且该码仍在框内，补发一次；已触发过的码不会重复触发。
      if (!lockedEmitted) emitIfAllowed(code)
      return
    }
    lockedCode = code
    lockedEmitted = false
    lastSeenAt = now
    emitIfAllowed(code)
  }

  async function openStream(): Promise<MediaStream> {
    const attempts: MediaStreamConstraints[] = [
      {
        audio: false,
        video: {
          facingMode: { ideal: 'environment' },
          width: { ideal: 1280 },
          height: { ideal: 720 },
        },
      },
      { audio: false, video: { facingMode: 'environment' } },
      { audio: false, video: true },
    ]
    let lastError: unknown = null
    for (const constraints of attempts) {
      try {
        return await navigator.mediaDevices.getUserMedia(constraints)
      } catch (err) {
        lastError = err
        const name = errorName(err)
        // 用户拒绝或安全策略：不再反复请求权限，直接给出说明。
        if (name === 'NotAllowedError' || name === 'PermissionDeniedError' || name === 'SecurityError') {
          throw err
        }
      }
    }
    throw lastError ?? new Error('Unable to open camera')
  }

  /** 按需动态加载 ZXing（仅 BarcodeDetector 不可用或需要回退时加载）。 */
  async function createZxingReader(): Promise<BrowserMultiFormatReaderType> {
    const [browserModule, libraryModule] = await Promise.all([
      import('@zxing/browser'),
      import('@zxing/library'),
    ])
    const hints = new Map<import('@zxing/library').DecodeHintType, unknown>()
    hints.set(libraryModule.DecodeHintType.POSSIBLE_FORMATS, [libraryModule.BarcodeFormat.EAN_13])
    hints.set(libraryModule.DecodeHintType.TRY_HARDER, true)
    return new browserModule.BrowserMultiFormatReader(hints, {
      delayBetweenScanAttempts: 180,
      delayBetweenScanSuccess: 240,
    })
  }

  function makeZxingCallback(gen: number) {
    return (result: ZxingResult | undefined, _err: unknown): void => {
      if (!running || gen !== generation) return
      const now = Date.now()
      if (result) {
        const code = (result.getText?.() ?? '').trim()
        if (!code) return
        if (lockedCode === code) {
          lastSeenAt = now
          if (!lockedEmitted) emitIfAllowed(code)
          return
        }
        acceptCode(code, now)
      } else if (lockedCode && now - lastSeenAt > ZXING_RELEASE_MS) {
        lockedCode = null
        lockedEmitted = false
      }
    }
  }

  /** 在已经播放的 video 上启动 ZXing 连续识别（复用同一摄像头流，不重新 getUserMedia）。 */
  async function startZxing(gen: number, video: HTMLVideoElement, reader: BrowserMultiFormatReaderType): Promise<void> {
    engine.value = 'zxing'
    status.value = 'scanning'
    let controls: IScannerControls | null = null
    try {
      controls = await reader.decodeFromVideoElement(video, makeZxingCallback(gen))
    } catch (err) {
      if (gen === generation) fail(gen, mapCameraError(err, '摄像头扫码启动失败'))
      return
    }
    if (!running || gen !== generation) {
      try {
        controls?.stop()
      } catch {
        /* 忽略 */
      }
      return
    }
    zxingControls = controls
  }

  function startFallbackWatchdog(gen: number): void {
    clearWatchdog()
    watchdogTimer = window.setTimeout(() => {
      watchdogTimer = undefined
      if (!running || gen !== generation || engine.value !== 'barcode-detector' || barcodeDetectorProven) {
        return
      }
      void fallbackToZxing('timeout')
    }, BDC_FALLBACK_TIMEOUT_MS)
  }

  /**
   * 保底切换：停止 BarcodeDetector 循环（保留摄像头流与同码停留状态），
   * 在同一 video 上启动 ZXing。仅当当前引擎仍是 barcode-detector 时生效，且只切换一次。
   */
  async function fallbackToZxing(reason: 'timeout' | 'errors'): Promise<void> {
    if (!running || engine.value !== 'barcode-detector' || fallbackInProgress) return
    const gen = generation
    fallbackInProgress = true
    fallbackReason.value = reason
    // 停止 detector 循环：使在途 detect 结果失效，避免旧循环继续触发/重复 onDetect。
    detectorLoopToken += 1
    clearWatchdog()
    if (loopTimer) {
      window.clearTimeout(loopTimer)
      loopTimer = undefined
    }
    detector = null
    if (reason === 'errors') {
      console.warn(
        `[一架书][扫码] BarcodeDetector 连续 ${BDC_MAX_CONSECUTIVE_ERRORS} 次识别报错，自动切换 ZXing 回退`,
      )
    } else {
      console.info(
        `[一架书][扫码] BarcodeDetector 在 ${(BDC_FALLBACK_TIMEOUT_MS / 1000).toFixed(1)} 秒内未识别到条码，自动切换 ZXing 回退`,
      )
    }
    try {
      const video = options.videoRef.value
      if (!video) throw new Error('video element missing')
      const reader = zxingReader ?? (await createZxingReader())
      if (!running || gen !== generation) return
      zxingReader = reader
      await startZxing(gen, video, reader)
    } catch {
      // 走到这里通常是 ZXing 动态加载失败或取景元素缺失；decodeFromVideoElement 的错误已在 startZxing 内处理。
      if (gen === generation) {
        fail(gen, {
          code: 'fallback-failed',
          title: '扫码引擎切换失败',
          message: 'BarcodeDetector 未能正常识别，切换 ZXing 也失败；请点击重试或使用手动输入。',
          retryable: true,
        })
      }
    } finally {
      fallbackInProgress = false
    }
  }

  function scheduleDetectorLoop(gen: number): void {
    const token = ++detectorLoopToken
    detectErrors = 0
    barcodeDetectorProven = false
    startFallbackWatchdog(gen)
    const tick = async (): Promise<void> => {
      if (!running || gen !== generation || token !== detectorLoopToken || !detector) return
      const video = options.videoRef.value
      if (video && video.readyState >= 2 && video.videoWidth > 0) {
        try {
          const results = await detector.detect(video)
          if (!running || gen !== generation || token !== detectorLoopToken) return
          detectErrors = 0
          const now = Date.now()
          const codes = (results ?? [])
            .map((item) => (item.rawValue ?? '').trim())
            .filter((code) => code.length > 0)
          if (codes.length) {
            // BarcodeDetector 已证明可用：取消首轮超时降级；此后即使画面长时间无码也保持原引擎。
            if (!barcodeDetectorProven) {
              barcodeDetectorProven = true
              clearWatchdog()
            }
          }
          if (lockedCode) {
            if (codes.includes(lockedCode)) {
              lastSeenAt = now
            } else if (codes.length) {
              // 锁定码已离开，画面中出现新码：立即接受新码。
              acceptCode(codes[0], now)
            } else if (now - lastSeenAt > FRAME_RELEASE_MS) {
              // 离开取景框一段时间后解锁，同一码再次进入可重新识别。
              lockedCode = null
              lockedEmitted = false
            }
          } else if (codes.length) {
            acceptCode(codes[0], now)
          }
        } catch {
          if (!running || gen !== generation || token !== detectorLoopToken) return
          detectErrors += 1
          if (detectErrors >= BDC_MAX_CONSECUTIVE_ERRORS) {
            // detect 连续抛错：交由保底逻辑切 ZXing（在途帧结果会被 token 失效）。
            void fallbackToZxing('errors')
            return
          }
        }
      }
      if (running && gen === generation && token === detectorLoopToken) {
        loopTimer = window.setTimeout(tick, DETECT_INTERVAL_MS)
      }
    }
    loopTimer = window.setTimeout(tick, 220)
  }

  async function start(): Promise<void> {
    if (status.value === 'starting' || status.value === 'scanning') return
    const gen = ++generation
    releaseResources()
    status.value = 'starting'
    error.value = null
    fallbackReason.value = null
    engine.value = 'none'

    try {
      if (!window.isSecureContext) {
        fail(gen, {
          code: 'insecure',
          title: '摄像头需要 HTTPS 才能使用',
          message:
            '当前页面不是 HTTPS（或本机 localhost），浏览器禁止网页访问摄像头。请改用 HTTPS 地址打开，或直接使用手动输入。',
          retryable: false,
        })
        return
      }
      if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== 'function') {
        fail(gen, {
          code: 'unsupported',
          title: '当前浏览器不支持摄像头',
          message: '未检测到可用的摄像头接口。请使用手动输入 ISBN，或更换新版 Chrome / 系统浏览器。',
          retryable: false,
        })
        return
      }
      const video = options.videoRef.value
      if (!video) {
        fail(gen, {
          code: 'not-ready',
          title: '取景区域尚未就绪',
          message: '请稍候重试，或直接使用手动输入。',
          retryable: true,
        })
        return
      }

      // 1) 识别引擎：优先 BarcodeDetector（EAN-13），否则回退 ZXing。
      let detectorReady = false
      const DetectorCtor = getBarcodeDetectorCtor()
      if (DetectorCtor) {
        try {
          const formats =
            typeof DetectorCtor.getSupportedFormats === 'function'
              ? await DetectorCtor.getSupportedFormats()
              : []
          if (gen !== generation) return
          if (Array.isArray(formats) && formats.includes('ean_13')) {
            detector = new DetectorCtor({ formats: ['ean_13'] })
            detectorReady = true
          }
        } catch {
          detector = null
        }
      }
      if (!detectorReady) {
        try {
          zxingReader = await createZxingReader()
          if (gen !== generation) return
        } catch {
          fail(gen, {
            code: 'unsupported',
            title: '当前浏览器不支持扫码识别',
            message:
              'BarcodeDetector 与 ZXing 均不可用。请使用手动输入 ISBN，或更换新版 Chrome / 系统浏览器。',
            retryable: false,
          })
          return
        }
      }

      // 2) 打开后置摄像头（不可用时逐级降级）。
      const mediaStream = await openStream()
      if (gen !== generation) {
        for (const track of mediaStream.getTracks()) track.stop()
        return
      }
      stream = mediaStream
      video.muted = true
      video.setAttribute('playsinline', 'true')
      video.srcObject = mediaStream
      await waitForVideo(video)
      if (gen !== generation) return
      try {
        await video.play()
      } catch {
        /* 部分浏览器由 ZXing 再次触发播放；BarcodeDetector 循环会等视频就绪 */
      }
      if (gen !== generation) return

      lockedCode = null
      lockedEmitted = false
      lastSeenAt = 0
      running = true

      if (detector) {
        engine.value = 'barcode-detector'
        status.value = 'scanning'
        console.info('[一架书][扫码] 识别引擎：BarcodeDetector（EAN-13）')
        scheduleDetectorLoop(gen)
        return
      }

      if (zxingReader) {
        console.info('[一架书][扫码] 识别引擎：ZXing（EAN-13；当前浏览器未使用 BarcodeDetector）')
        await startZxing(gen, video, zxingReader)
      }
    } catch (err) {
      if (gen === generation) fail(gen, mapCameraError(err))
    }
  }

  function stop(): void {
    generation += 1
    releaseResources()
    engine.value = 'none'
    if (status.value === 'starting' || status.value === 'scanning') status.value = 'idle'
  }

  async function retry(): Promise<void> {
    stop()
    await start()
  }

  onBeforeUnmount(() => {
    stop()
  })

  return {
    status: readonly(status),
    error: readonly(error),
    engine: readonly(engine),
    fallbackReason: readonly(fallbackReason),
    start,
    stop,
    retry,
  }
}
