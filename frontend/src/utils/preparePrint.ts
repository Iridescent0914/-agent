export async function preparePrint(): Promise<void> {
  const deadline = Date.now() + 15_000
  while (Array.from(document.querySelectorAll('.paper-print-page .question-formula')).some(host => host.getAttribute('data-math-ready') !== 'true')) {
    if (Date.now() > deadline) throw new Error('数学公式尚未加载完成，请刷新后重试')
    await new Promise(resolve => setTimeout(resolve, 50))
  }
  await Promise.all(Array.from(document.querySelectorAll<HTMLImageElement>('.paper-print-page img')).map(image => image.decode()))
  await document.fonts.ready
  await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
}
