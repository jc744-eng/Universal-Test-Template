const scale = 10n ** 12n
export function decimal(n) {
  return String(n / scale) + (n % scale ? '.' + String(n % scale).padStart(12,'0').replace(/0+$/, '') : '')
}
export function scaled(s) {
  const match = /^(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(s)
  if (!match) return null
  const [,whole,tail='',exp='0'] = match
  const digits = (whole+tail).replace(/^0+/,'')
  if (!digits) return 0n
  const significant = digits.replace(/0+$/, '')
  const power = 12 + Number(exp) - tail.length + digits.length - significant.length
  if (power < 0 || power > 27 || significant.length > 28) return null
  return BigInt(significant) * 10n ** BigInt(power)
}
