import request from '@/utils/request'

export function getKbDocumentPageList(params) {
  return request({
    url: '/api/kb/documents',
    method: 'get',
    params
  })
}

export function getKbDocument(documentId) {
  return request({
    url: `/api/kb/documents/${documentId}`,
    method: 'get'
  })
}

export function uploadKbDocument(data) {
  return request({
    url: '/api/kb/documents',
    method: 'post',
    data
  })
}

export function uploadKbDocumentsBatch(data) {
  return request({
    url: '/api/kb/documents/batch',
    method: 'post',
    data
  })
}

export function updateKbDocument(documentId, data) {
  return request({
    url: `/api/kb/documents/${documentId}`,
    method: 'put',
    data
  })
}

export function deleteKbDocument(documentId) {
  return request({
    url: `/api/kb/documents/${documentId}`,
    method: 'delete'
  })
}

export function reindexKbDocument(documentId) {
  return request({
    url: `/api/kb/documents/${documentId}/reindex`,
    method: 'post'
  })
}

export function searchKb(data) {
  return request({
    url: '/api/kb/search',
    method: 'post',
    data
  })
}
