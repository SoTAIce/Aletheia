import { describe, expect, it } from 'vitest'
import { dayGroup, dirName, formatBytes, parseCsvPreview, secondsText } from '../src/lib/format'

describe('format', () => {
  it('parses quoted CSV and stops at the row limit', () => {
    expect(parseCsvPreview('a,"b,c"\r\n"x""y",2\n\n3,4', 20)).toEqual([['a', 'b,c'], ['x"y', '2'], ['3', '4']])
    expect(parseCsvPreview('1\n2\n3\n', 2)).toEqual([['1'], ['2']])
  })

  it('groups days and formats numbers', () => {
    const now = new Date(2026, 11, 19, 12)
    expect(dayGroup(new Date(2026, 11, 19, 1).toISOString(), now)).toBe('今天')
    expect(dayGroup(new Date(2026, 11, 18, 23).toISOString(), now)).toBe('昨天')
    expect(dayGroup(new Date(2026, 11, 14).toISOString(), now)).toBe('最近 7 天')
    expect(dayGroup(new Date(2026, 10, 1).toISOString(), now)).toBe('更早')
    expect(secondsText(64.348)).toBe('64.3 秒')
    expect(secondsText(0.5)).toBe('0.50 秒')
    expect(secondsText(undefined)).toBe('—')
    expect(formatBytes(2048)).toBe('2 KB')
    expect(dirName('D:\\work\\proj\\')).toBe('proj')
  })
})
