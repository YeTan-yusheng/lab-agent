import { describe, expect, it } from 'vitest'
import { usePagination } from '@/composables/usePagination'

describe('usePagination', () => {
  it('uses default page_size and keeps extra filters', () => {
    const { params, total } = usePagination({ keywords: '实验室', status: null })

    expect(params.page).toBe(1)
    expect(params.page_size).toBe(10)
    expect(params.keywords).toBe('实验室')
    expect(params.status).toBeNull()
    expect(total.value).toBe(0)
  })

  it('supports a custom page size key', () => {
    const { params } = usePagination(
      { keywords: '' },
      { pageSize: 20, pageSizeKey: 'pageSize' }
    )

    expect(params.pageSize).toBe(20)
    expect(params.page_size).toBeUndefined()
  })
})