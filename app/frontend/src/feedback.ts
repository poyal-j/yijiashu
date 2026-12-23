/**
 * 扫码反馈：短促提示音（WebAudio）+ 轻震（navigator.vibrate，不支持则跳过）。
 * 不依赖任何音频文件或外部资源；首次用户手势后尝试解锁 AudioContext。
 */

let audioContext: AudioContext | null = null

function getAudioContext(): AudioContext | null {
  if (audioContext) return audioContext
  try {
    const Ctor =
      window.AudioContext ??
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
    if (!Ctor) return null
    audioContext = new Ctor()
    return audioContext
  } catch {
    return null
  }
}

/** 在用户手势（pointerdown / 点击）时调用，尽量解锁音频播放。 */
export function primeAudio(): void {
  try {
    const context = getAudioContext()
    if (context && context.state === 'suspended') {
      void context.resume().catch(() => undefined)
    }
  } catch {
    /* 静默忽略 */
  }
}

export function vibrate(pattern: number | number[] = 18): void {
  try {
    if (typeof navigator === 'undefined') return
    // 浏览器要求先有用户手势；未交互前跳过，避免控制台出现拦截报错。
    const activation = (navigator as Navigator & { userActivation?: { hasBeenActive?: boolean } }).userActivation
    if (activation && activation.hasBeenActive === false) return
    if (typeof navigator.vibrate === 'function') {
      navigator.vibrate(pattern)
    }
  } catch {
    /* 部分浏览器在无用户手势时会抛错，忽略 */
  }
}

/** 识别成功提示：短促双音 + 轻震；不支持时静默降级。 */
export function playScanFeedback(): void {
  vibrate(18)
  try {
    const context = getAudioContext()
    if (!context) return
    if (context.state === 'suspended') void context.resume().catch(() => undefined)
    const now = context.currentTime
    const oscillator = context.createOscillator()
    const gain = context.createGain()
    oscillator.type = 'sine'
    oscillator.frequency.setValueAtTime(880, now)
    oscillator.frequency.setValueAtTime(1174.66, now + 0.055)
    gain.gain.setValueAtTime(0.0001, now)
    gain.gain.exponentialRampToValueAtTime(0.16, now + 0.012)
    gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.17)
    oscillator.connect(gain)
    gain.connect(context.destination)
    oscillator.start(now)
    oscillator.stop(now + 0.19)
  } catch {
    /* 浏览器不支持/被策略阻止时静默跳过 */
  }
}
