import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { resourceStubs } from '@/views/__tests__/resourceStubs'

const api = vi.hoisted(() => ({
  getKbDocumentPageList: vi.fn(),
  uploadKbDocument: vi.fn(),
  uploadKbDocumentsBatch: vi.fn(),
  updateKbDocument: vi.fn(),
  deleteKbDocument: vi.fn(),
  reindexKbDocument: vi.fn(),
  searchKb: vi.fn()
}))

vi.mock('@/api/kb', () => api)

vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    ElMessage: { success: vi.fn(), warning: vi.fn(), info: vi.fn(), error: vi.fn() },
    ElMessageBox: { confirm: vi.fn().mockResolvedValue() }
  }
})

import { ElMessage } from 'element-plus'
import KnowledgeBase from '@/views/KnowledgeBase.vue'

const UploadStub = {
  props: ['onChange', 'onRemove', 'fileList', 'limit', 'autoUpload', 'accept'],
  template:
    '<div><button class="pick-file" type="button" @click="pick">选择文件</button><button class="pick-multiple" type="button" @click="pickMultiple">选择多个</button></div>',
  methods: {
    pick() {
      const raw = new File(['# rules'], '规则.md', { type: 'text/markdown' })
      this.$props.onChange({ raw }, [{ raw, name: '规则.md' }])
    },
    pickMultiple() {
      const first = new File(['# one'], '规则一.md', { type: 'text/markdown' })
      const second = new File(['# two'], '规则二.md', { type: 'text/markdown' })
      const files = [
        { raw: first, name: '规则一.md' },
        { raw: second, name: '规则二.md' }
      ]
      this.$props.onChange(files[0], files)
    }
  }
}

const row = {
  id: 1,
  title: '预约规则',
  source_name: '预约规则.md',
  version: 1,
  status: 1,
  index_status: 0,
  index_error: null,
  chunk_count: 0,
  update_time: '2026-12-04T10:00:00'
}

function mountPage() {
  return mount(KnowledgeBase, {
    global: {
      stubs: {
        ...resourceStubs,
        'el-upload': UploadStub,
        'el-alert': { template: '<div class="alert"><slot /></div>' }
      },
      directives: { loading: {} }
    }
  })
}

function findButton(wrapper, text) {
  return wrapper.findAll('button').find((button) => button.text() === text)
}

describe('KnowledgeBase 知识库管理页', () => {
  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset())
    api.getKbDocumentPageList.mockResolvedValue({
      data: { list: [row], total: 1 }
    })
    api.uploadKbDocument.mockResolvedValue({ data: {} })
    api.uploadKbDocumentsBatch.mockResolvedValue({
      data: { succeeded: 2, failed: 0, total: 2, items: [], errors: [] }
    })
    api.updateKbDocument.mockResolvedValue({ data: {} })
    api.deleteKbDocument.mockResolvedValue({ data: null })
    api.reindexKbDocument.mockResolvedValue({ data: {} })
    api.searchKb.mockResolvedValue({
      data: {
        query: '',
        results: [],
        total: 0,
        duration_ms: 0,
        degraded: false,
        retrieval_method: 'empty'
      }
    })
    ElMessage.success.mockClear()
    ElMessage.warning.mockClear()
    ElMessage.info.mockClear()
    ElMessage.error.mockClear()
  })

  it('loads and renders knowledge documents', async () => {
    const wrapper = mountPage()
    await flushPromises()

    expect(api.getKbDocumentPageList).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('预约规则')
    expect(wrapper.text()).toContain('待索引')
  })

  it('uploads a selected file with title and status', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '上传文档').trigger('click')
    await nextTick()
    await wrapper.find('.pick-file').trigger('click')
    await wrapper
      .find('input[placeholder="默认使用文件名"]')
      .setValue('新规则')
    await findButton(wrapper, '上传').trigger('click')
    await flushPromises()

    expect(api.uploadKbDocument).toHaveBeenCalledTimes(1)
    const formData = api.uploadKbDocument.mock.calls[0][0]
    expect(formData.get('title')).toBe('新规则')
    expect(formData.get('status')).toBe('1')
    expect(formData.get('file').name).toBe('规则.md')
  })

  it('uploads multiple files through the batch endpoint', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '上传文档').trigger('click')
    await nextTick()
    await wrapper.find('.pick-multiple').trigger('click')
    await nextTick()
    expect(wrapper.find('input[placeholder="默认使用文件名"]').exists()).toBe(false)

    await findButton(wrapper, '上传').trigger('click')
    await flushPromises()

    expect(api.uploadKbDocumentsBatch).toHaveBeenCalledTimes(1)
    expect(api.uploadKbDocument).not.toHaveBeenCalled()
    const formData = api.uploadKbDocumentsBatch.mock.calls[0][0]
    const files = formData.getAll('files')
    expect(files).toHaveLength(2)
    expect(files.map((file) => file.name)).toEqual(['规则一.md', '规则二.md'])
    expect(formData.get('status')).toBe('1')
  })

  it('toggles status and triggers reindex', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '停用').trigger('click')
    await flushPromises()
    expect(api.updateKbDocument).toHaveBeenCalledWith(1, { status: 2 })

    await findButton(wrapper, '重新索引').trigger('click')
    await flushPromises()
    expect(api.reindexKbDocument).toHaveBeenCalledWith(1)
  })

  it('deletes a document after confirmation', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '删除').trigger('click')
    await flushPromises()

    expect(api.deleteKbDocument).toHaveBeenCalledWith(1)
  })

  it('runs retrieval debug and renders hits', async () => {
    api.searchKb.mockResolvedValue({
      data: {
        query: '开放时间',
        results: [
          {
            title: '开放时间',
            source_name: '开放时间.md',
            heading: '实验室开放时间',
            document_id: 1,
            chunk_id: 12,
            score: 0.4567,
            vector_score: 0.8,
            bm25_score: 2.3456,
            snippet: '实验室开放时间为每天八点到二十二点'
          }
        ],
        total: 1,
        duration_ms: 12,
        degraded: false,
        retrieval_method: 'hybrid'
      }
    })
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '检索调试').trigger('click')
    await nextTick()
    await wrapper.find('input[placeholder="请输入查询内容"]').setValue('  开放时间  ')
    await findButton(wrapper, '检索').trigger('click')
    await flushPromises()

    expect(api.searchKb).toHaveBeenCalledWith({ query: '开放时间', top_k: 5 })
    const dialogText = wrapper.find('.dialog').text()
    expect(dialogText).toContain('开放时间.md')
    expect(dialogText).toContain('实验室开放时间')
    expect(dialogText).toContain('实验室开放时间为每天八点到二十二点')
    expect(dialogText).toContain('0.4567')
    expect(dialogText).toContain('0.8000')
    expect(dialogText).toContain('2.3456')
    expect(dialogText).toContain('命中总数：1')
    expect(dialogText).toContain('耗时：12 ms')
    expect(dialogText).toContain('检索模式：hybrid')

    await findButton(wrapper, '检索调试').trigger('click')
    await nextTick()
    const resetText = wrapper.find('.dialog').text()
    expect(resetText).toContain('命中总数：0')
    expect(resetText).toContain('耗时：0 ms')
    expect(resetText).toContain('检索模式：-')
  })

  it('shows degraded hint when retrieval falls back to bm25_only', async () => {
    api.searchKb.mockResolvedValue({
      data: {
        query: '开放时间',
        results: [
          {
            title: '开放时间',
            source_name: '开放时间.md',
            heading: '实验室开放时间',
            document_id: 1,
            chunk_id: 12,
            score: 0.4567,
            vector_score: null,
            bm25_score: 2.3456,
            snippet: '实验室开放时间为每天八点到二十二点'
          }
        ],
        total: 1,
        duration_ms: 8,
        degraded: true,
        retrieval_method: 'bm25_only'
      }
    })
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '检索调试').trigger('click')
    await nextTick()
    await wrapper.find('input[placeholder="请输入查询内容"]').setValue('开放时间')
    await findButton(wrapper, '检索').trigger('click')
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('降级')
    expect(text).toContain('BM25')
    expect(text).toContain('命中总数：1')
    expect(text).toContain('耗时：8 ms')
    expect(text).toContain('检索模式：bm25_only')
  })

  it('shows empty message when retrieval has no results', async () => {
    api.searchKb.mockResolvedValue({
      data: {
        query: '量子纠缠',
        results: [],
        total: 0,
        duration_ms: 5,
        degraded: false,
        retrieval_method: 'hybrid'
      }
    })
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '检索调试').trigger('click')
    await nextTick()
    await wrapper.find('input[placeholder="请输入查询内容"]').setValue('量子纠缠')
    await findButton(wrapper, '检索').trigger('click')
    await flushPromises()

    expect(api.searchKb).toHaveBeenCalledWith({ query: '量子纠缠', top_k: 5 })
    expect(ElMessage.info).toHaveBeenCalledWith('未找到相关文档')
    const text = wrapper.text()
    expect(text).toContain('命中总数：0')
    expect(text).toContain('耗时：5 ms')
    expect(text).toContain('检索模式：hybrid')
  })

  it('blocks empty retrieval query before calling the API', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '检索调试').trigger('click')
    await nextTick()
    await findButton(wrapper, '检索').trigger('click')
    await flushPromises()

    expect(api.searchKb).not.toHaveBeenCalled()
    expect(ElMessage.warning).toHaveBeenCalledWith('请输入查询内容')

    ElMessage.warning.mockClear()
    await wrapper.find('input[placeholder="请输入查询内容"]').setValue('   ')
    await findButton(wrapper, '检索').trigger('click')
    await flushPromises()

    expect(api.searchKb).not.toHaveBeenCalled()
    expect(ElMessage.warning).toHaveBeenCalledWith('请输入查询内容')
  })

  it('shows error message when retrieval request fails', async () => {
    api.searchKb.mockRejectedValue(new Error('network error'))
    const wrapper = mountPage()
    await flushPromises()

    await findButton(wrapper, '检索调试').trigger('click')
    await nextTick()
    await wrapper.find('input[placeholder="请输入查询内容"]').setValue('开放时间')
    await findButton(wrapper, '检索').trigger('click')
    await flushPromises()

    expect(ElMessage.error).toHaveBeenCalledWith('检索失败，请稍后重试')
  })
})