/**
 * 图片预处理：把相册/相机图片压缩为最长边 ≤1600px 的 JPEG，减少上传体积并去除 EXIF。
 * 后端仍会再做一次真实图片校验、去 EXIF 与尺寸限制。
 */
const MAX_INPUT_BYTES = 25 * 1024 * 1024

function loadImage(url: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const image = new Image()
    image.onload = () => resolve(image)
    image.onerror = () => reject(new Error('图片无法读取，请换一张 JPG/PNG 图片，或用手机直接拍摄'))
    image.src = url
  })
}

export async function prepareImageFile(file: File, maxSide = 1600, quality = 0.88): Promise<File> {
  if (!file.type.startsWith('image/')) {
    throw new Error('请选择图片文件（JPG/PNG/WebP）')
  }
  if (file.size > MAX_INPUT_BYTES) {
    throw new Error('图片过大（超过 25MB），请换一张或直接拍摄')
  }
  const objectUrl = URL.createObjectURL(file)
  try {
    const image = await loadImage(objectUrl)
    const sourceWidth = image.naturalWidth || image.width
    const sourceHeight = image.naturalHeight || image.height
    if (!sourceWidth || !sourceHeight) throw new Error('图片尺寸异常，请换一张图片')
    if (sourceWidth < 100 || sourceHeight < 100) throw new Error('图片太小，请上传清晰的书封照片')
    const scale = Math.min(1, maxSide / Math.max(sourceWidth, sourceHeight))
    const width = Math.max(1, Math.round(sourceWidth * scale))
    const height = Math.max(1, Math.round(sourceHeight * scale))
    const canvas = document.createElement('canvas')
    canvas.width = width
    canvas.height = height
    const context = canvas.getContext('2d')
    if (!context) throw new Error('当前浏览器无法处理图片，请换一个浏览器或直接拍摄')
    context.fillStyle = '#ffffff'
    context.fillRect(0, 0, width, height)
    context.drawImage(image, 0, 0, width, height)
    const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, 'image/jpeg', quality))
    if (!blob) throw new Error('图片处理失败，请换一张图片')
    return new File([blob], 'cover.jpg', { type: 'image/jpeg' })
  } finally {
    URL.revokeObjectURL(objectUrl)
  }
}

export function prepareCoverFile(file: File): Promise<File> {
  return prepareImageFile(file, 1600, 0.88)
}
