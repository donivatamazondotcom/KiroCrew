/**
 * The @ picker's source asks the file search for the project's extra folders
 * (`files.picker_extra_roots`); `embedPickerSource` and the folder panel and file
 * rail, which call `api.fileSearch` directly, do not.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const fileSearch = vi.fn(async () => ({ results: [], root: '/p' }))
vi.mock('../api/client', () => ({ api: { fileSearch: (...args: unknown[]) => fileSearch(...(args as [])) } }))

import { dashboardPickerSource } from './dashboardPickerSource'

describe('dashboardPickerSource.fileSearch', () => {
  beforeEach(() => fileSearch.mockClear())

  it('requests the extra folders', async () => {
    const ctl = new AbortController()
    await dashboardPickerSource.fileSearch!('note', '/p', ctl.signal)
    expect(fileSearch).toHaveBeenCalledWith('note', '/p', ctl.signal, undefined, undefined, true)
  })
})
