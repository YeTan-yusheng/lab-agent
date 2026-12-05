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
  reindexKbDocument: vi.fn()
}))

vi.mock('@/api/kb', () => api)

vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    ElMessage: { success: vi.fn(), warning: vi.fn() },
    ElMessageBox: { confirm: vi.fn().mockResolvedValue() }
  }
})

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
        'el-upload': UploadStub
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
})