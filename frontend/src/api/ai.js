import http, { ensureAccessToken } from './http'

// 历史由服务端按登录账号维护，浏览器不参与拼接上下文。
export const chatWithAi = ({ message }) => http.post('/ai/chat', { message }, { timeout: 180_000 })

// 服务端持有完整历史；刷新/换标签后从这里恢复界面，不再只依赖 sessionStorage。
export const fetchAiHistory = (limit = 40) =>
  http.get('/ai/conversation/messages', { params: { limit }, timeout: 10_000 })

// 历史接口为控制体积会略过大表格，点开时单独取这一条的完整结果。
export const fetchMessageResult = (messageId) =>
  http.get(`/ai/conversation/messages/${messageId}/result`, { timeout: 10_000 })

/**
 * 流式聊天：SSE over fetch。
 *
 * 不用 EventSource 的原因：它不能设置请求头，JWT 只能塞进 query，等于把凭证写进访问日志。
 * 也不用 axios：浏览器端拿不到增量流，只能等整个响应结束。
 *
 * @returns {Promise<{reply: string, finished: boolean}>}
 */
export async function chatStream({
  message,
  signal,
  taskId,
  expectedVersion,
  onDelta,
  onSources,
  onKnowledge,
  onData,
  onChange,
  onDone,
}) {
  const token = await ensureAccessToken()
  const response = await fetch('/api/ai/chat/stream', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({
      message,
      ...(taskId ? { taskId } : {}),
      ...(expectedVersion ? { expectedVersion } : {}),
    }),
    signal,
  })

  if (!response.ok) {
    let detail = ''
    try {
      const body = await response.json()
      detail = body?.message || ''
    } catch {
      // 非 JSON 错误体（网关超时页）没有可展示信息，走下面的兜底文案
    }
    const error = new Error(
      detail || (response.status === 429 ? '请求太频繁或额度已用完，请稍后再试' : 'AI 服务暂时不可用'),
    )
    error.status = response.status
    throw error
  }
  if (!response.body) throw new Error('当前浏览器不支持流式响应')

  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let reply = ''
  let finished = false
  let actionResult = {}
  // 结构化查询结果与正文分开传：表格可以比文字先到，也可以单独渲染。
  let dataResult = null
  // 变更预览卡同理：先到卡，再等用户点确认，正文只说明改了什么。
  let changePreview = null

  const dispatch = (frame) => {
    let event = 'message'
    const dataLines = []
    for (const line of frame.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim()
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).replace(/^ /, ''))
    }
    const data = dataLines.join('\n')
    if (event === 'message') {
      reply += data
      onDelta?.(data)
    } else if (event === 'sources') {
      try { onSources?.(JSON.parse(data)) } catch { /* 引用解析失败不影响正文 */ }
    } else if (event === 'knowledge') {
      try { onKnowledge?.(JSON.parse(data)?.status) } catch { /* 同上 */ }
    } else if (event === 'data_result') {
      try {
        dataResult = JSON.parse(data)
        onData?.(dataResult)
      } catch { /* 结果解析失败不影响已经到达的正文 */ }
    } else if (event === 'change_preview') {
      try {
        changePreview = JSON.parse(data)
        onChange?.(changePreview)
      } catch { /* 预览解析失败不影响正文 */ }
    } else if (event === 'action') {
      const result = JSON.parse(data)
      if (result && typeof result === 'object') actionResult = result
    } else if (event === 'done') {
      finished = true
      onDone?.(data)
    } else if (event === 'error') {
      throw new Error(data || 'AI 服务调用失败')
    }
  }

  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    buffer = buffer.replace(/\r\n/g, '\n')
    let index = buffer.indexOf('\n\n')
    while (index >= 0) {
      const frame = buffer.slice(0, index)
      buffer = buffer.slice(index + 2)
      if (frame.trim()) dispatch(frame.replace(/\r\n/g, '\n'))
      index = buffer.indexOf('\n\n')
    }
  }
  if (buffer.trim()) dispatch(buffer.replace(/\r\n/g, '\n'))
  if (!finished) throw new Error('回复连接中断，请刷新查看会话后重试')
  return { ...actionResult, dataResult, changePreview, reply, finished }
}

// ---------------- 饮食任务（LangGraph 工作流）----------------
// 有 taskId 的卡只走 resume；无 taskId 的旧卡仍走 createDietRecord，两条路径互斥。

function newRequestId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID()
  return `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

export const createDietTask = (payload) =>
  http.post('/ai/tasks/diet-record', payload, { timeout: 30_000 })

export const fetchActiveDietTask = () => http.get('/ai/tasks/active', { timeout: 10_000 })

export const fetchDietTask = (taskId) => http.get(`/ai/tasks/${taskId}`, { timeout: 10_000 })

/**
 * 提交补充/选择/修改/确认/取消。
 * @param {object} options.requestId 相同逻辑命令重试时必须复用同一个 id，
 *   否则服务端会把重试当成新命令再推进一次图。
 */
export const resumeDietTask = async (taskId, payload, { requestId } = {}) =>
  http.post(`/ai/tasks/${taskId}/resume`, payload, {
    timeout: 30_000,
    headers: { 'X-Request-Id': requestId || newRequestId() },
  })


// ---------------- 受控写操作：确认 / 取消 ----------------
// 预览卡上的两个按钮。确认是唯一会真正写库的入口，重复点击由后端幂等键兜住。
export const confirmDietChange = (changeId) =>
  http.post(`/ai/diet-change/${encodeURIComponent(changeId)}/confirm`, {}, { timeout: 30_000 })

export const cancelDietChange = (changeId) =>
  http.post(`/ai/diet-change/${encodeURIComponent(changeId)}/cancel`, {}, { timeout: 15_000 })
