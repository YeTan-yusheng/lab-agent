<template>
  <div>
    <el-card>
      <template #header>
        <div style="font-size: 16px; font-weight: bold">知识库管理</div>
      </template>

      <div style="margin-bottom: 10px">
        <el-input
          v-model="params.keywords"
          placeholder="请输入标题或来源查询"
          style="width: 240px; margin-right: 8px"
          clearable
          @keyup.enter="handleSearch"
          @clear="handleSearch"
        />
        <el-select
          v-model="params.status"
          placeholder="文档状态"
          clearable
          style="width: 130px; margin-right: 8px"
          @change="handleSearch"
        >
          <el-option label="草稿" :value="0" />
          <el-option label="启用" :value="1" />
          <el-option label="停用" :value="2" />
        </el-select>
        <el-select
          v-model="params.index_status"
          placeholder="索引状态"
          clearable
          style="width: 130px; margin-right: 8px"
          @change="handleSearch"
        >
          <el-option label="待索引" :value="0" />
          <el-option label="索引中" :value="1" />
          <el-option label="就绪" :value="2" />
          <el-option label="失败" :value="3" />
        </el-select>
        <el-button type="primary" :icon="Search" @click="handleSearch">查询</el-button>
        <el-button :icon="Refresh" @click="handleReset">重置</el-button>
        <el-button type="success" :icon="Upload" @click="openUpload">上传文档</el-button>
        <el-button type="warning" :icon="Operation" @click="handleDebug">检索调试</el-button>
      </div>

      <el-table
        :header-cell-style="{ backgroundColor: '#f5f7fa', color: '#333' }"
        :data="tableData"
        style="width: 100%"
        v-loading="loading"
      >
        <el-table-column prop="title" label="标题" min-width="160" />
        <el-table-column prop="source_name" label="来源" min-width="160" />
        <el-table-column prop="version" label="版本" width="70" />
        <el-table-column prop="status" label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="statusTagType(row.status)">
              {{ statusText(row.status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="index_status" label="索引状态" width="100">
          <template #default="{ row }">
            <el-tag :type="indexStatusTagType(row.index_status)">
              {{ indexStatusText(row.index_status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="chunk_count" label="分块数" width="80" />
        <el-table-column prop="index_error" label="失败原因" min-width="150">
          <template #default="{ row }">
            {{ row.index_error || '-' }}
          </template>
        </el-table-column>
        <el-table-column prop="update_time" label="更新时间" width="170">
          <template #default="{ row }">
            {{ formatTime(row.update_time) }}
          </template>
        </el-table-column>
        <el-table-column label="操作" width="250">
          <template #default="{ row }">
            <el-button type="primary" text bg @click="toggleStatus(row)">
              {{ row.status === 1 ? '停用' : '启用' }}
            </el-button>
            <el-button type="warning" text bg @click="handleReindex(row)"> 重新索引 </el-button>
            <el-button type="danger" text bg @click="handleDelete(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div style="margin-top: 10px; display: flex; justify-content: flex-end">
        <el-pagination
          v-model:current-page="params.page"
          v-model:page-size="params.page_size"
          :total="total"
          background
          layout="total, prev, pager, next"
          @current-change="load"
        />
      </div>
    </el-card>

    <el-dialog v-model="dialogVisible" title="上传知识库文档" width="500">
      <el-form :model="form" label-width="70px" style="padding-top: 10px">
        <el-form-item label="文件">
          <div @drop.capture="rejectDirectoryDrop">
            <el-upload
              :auto-upload="false"
              multiple
              :limit="10"
              :file-list="fileList"
              :on-change="handleFileChange"
              :on-remove="handleFileRemove"
              :on-exceed="handleExceed"
              accept=".md,.txt,.pdf,.docx"
              drag
            >
              <el-icon class="el-icon--upload"><upload-filled /></el-icon>
              <div>拖拽文件到此处或<em>点击上传</em></div>

              <div style="color: #909399; font-size: 12px; line-height: 18px; margin-left: 8px">
                支持 md、txt、pdf、docx，单文件不超过 10 MB，最多 10 个文件
              </div>
            </el-upload>
          </div>
        </el-form-item>
        <el-form-item v-if="selectedFiles.length <= 1" label="标题">
          <el-input v-model="form.title" maxlength="200" placeholder="默认使用文件名" />
        </el-form-item>
        <el-form-item label="状态">
          <el-radio-group v-model="form.status">
            <el-radio :value="1">启用</el-radio>
            <el-radio :value="0">草稿</el-radio>
          </el-radio-group>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="formLoading" @click="submitUpload"> 上传 </el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="debugDialogVisible" title="检索调试" width="90%" top="60px">
      <div style="margin-bottom: 18px">
        <el-input
          v-model="debugForm.query"
          placeholder="请输入查询内容"
          style="width: 400px; margin-right: 15px"
          @keyup.enter="submitRetrieval"
        />
        <div style="display: inline-block; margin-right: 15px">
          <span style="margin-right: 8px">top_k:</span>
          <el-input-number v-model="debugForm.top_k" :min="1" :max="10" />
        </div>
        <el-button type="primary" :loading="formLoading" @click="submitRetrieval"> 检索 </el-button>
      </div>

      <el-alert v-if="debugDegraded" type="warning" :closable="false" style="margin-bottom: 12px">
        向量检索不可用，当前已降级为 BM25 检索
      </el-alert>

      <div class="debug-summary" style="margin-bottom: 10px; color: #606266; font-size: 13px">
        <span>命中总数：{{ debugSummary.total }}</span>
        <span style="margin-left: 16px">耗时：{{ debugSummary.duration_ms }} ms</span>
        <span style="margin-left: 16px">检索模式：{{ debugSummary.retrieval_method || '-' }}</span>
      </div>

      <el-table
        :data="pagedResultList"
        size="small"
        height="650px"
        :header-cell-style="{ backgroundColor: '#f5f7fa', color: '#333' }"
      >
        <el-table-column prop="title" label="标题" width="200" />
        <el-table-column prop="source_name" label="来源" width="200" />
        <el-table-column prop="heading" label="章节" width="260" />
        <el-table-column prop="document_id" label="文档id" width="100" />
        <el-table-column prop="chunk_id" label="分块id" width="100" />
        <el-table-column prop="score" label="融合分数" width="100" />
        <el-table-column prop="vector_score" label="向量分数" width="100" />
        <el-table-column prop="bm25_score" label="bm25分数" width="100" />
        <el-table-column prop="snippet" label="片段" />
        <template #empty>
          <el-empty description="没有找到知识库依据" />
        </template>
      </el-table>
    </el-dialog>
  </div>
</template>

<script setup>
import { reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Refresh, Search, UploadFilled, Upload, Operation } from '@element-plus/icons-vue'
import {
  deleteKbDocument,
  getKbDocumentPageList,
  reindexKbDocument,
  updateKbDocument,
  uploadKbDocument,
  uploadKbDocumentsBatch,
  searchKb
} from '@/api/kb'
import { usePagination } from '@/composables/usePagination'

const { params, total, setTotal } = usePagination(
  { keywords: '', status: undefined, index_status: undefined },
  { pageSizeKey: 'page_size' }
)
const loading = ref(false)
const tableData = ref([])
const dialogVisible = ref(false)
const formLoading = ref(false)
const fileList = ref([])
const selectedFiles = ref([])
const form = reactive({ title: '', status: 1 })
const debugDialogVisible = ref(false)
const debugForm = reactive({ query: '', top_k: 5 })
const pagedResultList = ref([])
const debugDegraded = ref(false)
const debugSummary = reactive({ total: 0, duration_ms: 0, retrieval_method: '' })

const statusText = (value) => ({ 0: '草稿', 1: '启用', 2: '停用' })[value] || value
const statusTagType = (value) => ({ 0: 'info', 1: 'success', 2: 'warning' })[value] || 'info'
const indexStatusText = (value) =>
  ({ 0: '待索引', 1: '索引中', 2: '就绪', 3: '失败' })[value] || value
const indexStatusTagType = (value) =>
  ({ 0: 'info', 1: 'warning', 2: 'success', 3: 'danger' })[value] || 'info'

const formatTime = (value) => (value ? String(value).replace('T', ' ').slice(0, 19) : '-')

async function load() {
  loading.value = true
  try {
    const query = { ...params }
    if (query.status === '' || query.status === null) delete query.status
    if (query.index_status === '' || query.index_status === null) {
      delete query.index_status
    }
    const res = await getKbDocumentPageList(query)
    tableData.value = res.data.list
    setTotal(res.data.total)
  } finally {
    loading.value = false
  }
}

function handleSearch() {
  params.page = 1
  load()
}

function handleReset() {
  params.keywords = ''
  params.status = undefined
  params.index_status = undefined
  params.page = 1
  load()
}

function openUpload() {
  form.title = ''
  form.status = 1
  fileList.value = []
  selectedFiles.value = []
  dialogVisible.value = true
}

function handleFileChange(file, files) {
  fileList.value = files
  selectedFiles.value = files.map((item) => item.raw).filter(Boolean)
}

function handleFileRemove(file, files) {
  fileList.value = files
  selectedFiles.value = files.map((item) => item.raw).filter(Boolean)
}

function handleExceed() {
  ElMessage.warning('单次最多上传 10 个文件')
}

function rejectDirectoryDrop(event) {
  const items = Array.from(event.dataTransfer?.items || [])
  const containsDirectory = items.some((item) => {
    const entry = item.webkitGetAsEntry?.()
    return entry?.isDirectory
  })

  if (containsDirectory) {
    event.preventDefault()
    event.stopPropagation()
    ElMessage.warning('不支持拖拽文件夹，请选择文件')
  }
}

async function submitUpload() {
  if (!selectedFiles.value.length) {
    ElMessage.warning('请选择文件')
    return
  }
  formLoading.value = true
  try {
    if (selectedFiles.value.length === 1) {
      const data = new FormData()
      data.append('file', selectedFiles.value[0])
      if (form.title.trim()) data.append('title', form.title.trim())
      data.append('status', String(form.status))
      try {
        await uploadKbDocument(data)
        ElMessage.success('上传成功，等待索引')
      } catch {}
    } else {
      const data = new FormData()
      selectedFiles.value.forEach((file) => data.append('files', file))
      data.append('status', String(form.status))
      try {
        const res = await uploadKbDocumentsBatch(data)
        const result = res.data
        if (result.failed) {
          ElMessage.warning(`上传完成：成功 ${result.succeeded} 个，失败 ${result.failed} 个`)
        } else {
          ElMessage.success(`上传成功 ${result.succeeded} 个文件，等待索引`)
        }
      } catch {}
    }
    dialogVisible.value = false
    await load()
  } finally {
    formLoading.value = false
  }
}

async function toggleStatus(row) {
  const nextStatus = row.status === 1 ? 2 : 1
  await updateKbDocument(row.id, { status: nextStatus })
  ElMessage.success(nextStatus === 1 ? '已启用' : '已停用')
  await load()
}

async function handleReindex(row) {
  await reindexKbDocument(row.id)
  ElMessage.success('已加入重新索引队列')
  await load()
}

async function handleDelete(row) {
  try {
    await ElMessageBox.confirm(`确认删除知识库文档 [${row.title}] ？`, '确认删除', {
      type: 'warning'
    })
    await deleteKbDocument(row.id)
    ElMessage.success('删除成功')
    await load()
  } catch (error) {
    if (error !== 'cancel' && error !== 'close') throw error
  }
}

function handleDebug() {
  debugForm.query = ''
  debugForm.top_k = 5
  pagedResultList.value = []
  debugDegraded.value = false
  debugSummary.total = 0
  debugSummary.duration_ms = 0
  debugSummary.retrieval_method = ''
  debugDialogVisible.value = true
}

async function submitRetrieval() {
  if (!debugForm.query.trim()) {
    ElMessage.warning('请输入查询内容')
    return
  }
  formLoading.value = true
  try {
    const res = await searchKb({ query: debugForm.query.trim(), top_k: debugForm.top_k })

    const data = res.data
    debugDegraded.value = Boolean(data.degraded)
    debugSummary.total = data.total ?? 0
    debugSummary.duration_ms = data.duration_ms ?? 0
    debugSummary.retrieval_method = data.retrieval_method || ''

    if (data.total === 0) {
      pagedResultList.value = []
      ElMessage.info('未找到相关文档')
    } else {
      pagedResultList.value = data.results.map((item) => ({
        ...item,
        score: item.score == null ? '-' : Number(item.score).toFixed(4),
        vector_score: item.vector_score == null ? '-' : Number(item.vector_score).toFixed(4),
        bm25_score: item.bm25_score == null ? '-' : Number(item.bm25_score).toFixed(4)
      }))
    }
  } catch {
    ElMessage.error('检索失败，请稍后重试')
  } finally {
    formLoading.value = false
  }
}

load()
</script>
