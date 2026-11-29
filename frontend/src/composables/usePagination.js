import { reactive, ref } from 'vue'

export function usePagination(
  initialParams = {},
  { pageSize = 10, pageSizeKey = 'page_size' } = {}
) {
  const params = reactive({
    page: 1,
    [pageSizeKey]: pageSize,
    ...initialParams
  })
  const total = ref(0)

  const setTotal = (value) => {
    total.value = value ?? 0
  }

  const resetPage = () => {
    params.page = 1
  }

  return { params, total, setTotal, resetPage }
}