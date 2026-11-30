// Keep the suggested PDF name usable on Windows as well as macOS/Linux.
export function printFilename(title: string, studentCode: string): string {
  const clean = (value: string) => value.replace(/[<>:"/\\|?*\u0000-\u001f\u007f]/g, '_').trim().replace(/[. ]+$/g, '').slice(0, 80) || '未命名'
  return `${clean(title)}-${clean(studentCode)}`
}
