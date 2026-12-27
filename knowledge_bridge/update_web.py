"""Drain existing web work before an authorized update handoff."""
import sys
import threading
from filelock import FileLock, Timeout
from .update_quiesce import RuntimeMutationToken, UpdateAdmission


class WebUpdateCoordinator:
    def __init__(self, app, context, stop_workers, resume_workers, *, mutation_token=None):
        self.app, self.context = app, context
        self.admission = UpdateAdmission()
        self.stop_workers, self.resume_workers = stop_workers, resume_workers
        self.mutation_token = mutation_token if mutation_token is not None else RuntimeMutationToken()
        self._context_lock = threading.RLock()

    def rebind_context(self, context):
        with self._context_lock:
            self.context = context

    def busy_details(self):
        reasons = []
        blocking = []
        butler_info = None
        active_requests = int(self.admission.active)
        if active_requests:
            reasons.append('正在完成界面请求')
        butler = getattr(self.app.state, 'local_butler', None)
        if butler:
            try:
                if hasattr(butler, 'active_jobs_summary'):
                    summary = butler.active_jobs_summary()
                    if summary:
                        butler_info = summary
                        reasons.append('管家问答或工具任务尚未完成')
                else:
                    with butler.db() as db:
                        if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():
                            butler_info = {'active_count': 1}
                            reasons.append('管家问答或工具任务尚未完成')
            except Exception:
                butler_info = {'active_count': 1, 'unverified': True}
                reasons.append('暂时无法核验管家任务')
        objects = getattr(self.app.state, 'knowledge_object_jobs', None)
        if objects:
            with objects._lock:
                if objects._cancel:
                    reason = '资料导入或迁移尚未完成'
                    reasons.append(reason)
                    blocking.append({'kind': 'knowledge_object_jobs', 'reason': reason})
        models = getattr(self.app.state, 'butler_models', None)
        if models and models.worker and models.worker.is_alive():
            reason = '模型下载或验证尚未完成'
            reasons.append(reason)
            blocking.append({'kind': 'butler_models', 'reason': reason})
        extensions = getattr(self.app.state, 'extension_manager', None)
        if extensions is not None:
            ext_busy, ext_reason = extensions.is_busy()
            if ext_busy:
                reason = ext_reason or '可选扩展包正在安装或卸载'
                reasons.append(reason)
                blocking.append({'kind': 'extension_manager', 'reason': reason})
        index = sys.modules.get('knowledge_bridge.evidence_index')
        if index:
            with index._TASK_LOCK:
                if any(row.get('_thread') and row['_thread'].is_alive() for row in index._TASKS.values()):
                    reason = '索引任务尚未完成'
                    reasons.append(reason)
                    blocking.append({'kind': 'evidence_index_task', 'reason': reason})
            thread = index._SYNC_THREAD
            if thread and thread.is_alive():
                reason = '增量索引尚未完成'
                reasons.append(reason)
                blocking.append({'kind': 'evidence_index_sync', 'reason': reason})
        ws_vector = sys.modules.get('knowledge_bridge.workspace_vector')
        if ws_vector:
            with ws_vector._TASK_LOCK:
                if any(row.get('_thread') and row['_thread'].is_alive() for row in ws_vector._ACTIVE.values()):
                    reason = '本机资料向量索引尚未完成'
                    reasons.append(reason)
                    blocking.append({'kind': 'workspace_vector', 'reason': reason})
        with self._context_lock:
            context = self.context
        if context and getattr(context, 'initialized', False):
            for path in (context.index_root('formal') / 'write.lock',
                         context.versions / 'formal-memory/writer.lock'):
                if not path.parent.exists():
                    continue
                try:
                    with FileLock(str(path), timeout=0):pass
                except Timeout:
                    reason = '正在安全写入资料或索引'
                    reasons.append(reason)
                    blocking.append({'kind': 'write_lock', 'reason': reason, 'path': path.name})
                except OSError:
                    reason = '暂时无法核验资料写入状态'
                    reasons.append(reason)
                    blocking.append({'kind': 'write_lock_unverified', 'reason': reason, 'path': path.name})
        return {
            'reasons': reasons,
            'active_requests': active_requests,
            'butler': butler_info,
            'blocking': blocking,
            'has_blocking': bool(blocking),
        }

    def busy(self):
        return list(self.busy_details()['reasons'])

    def _enter_mutation_guard(self, token=None):
        if token is not None:
            return self.mutation_token.owns(token), None
        temp = self.mutation_token.acquire('online_update', 'coordinator_direct')
        if temp is not None:
            return True, temp
        holder = self.mutation_token.holder()
        if holder is not None and holder.get('owner') == 'online_update':
            return True, None
        temp = self.mutation_token.acquire('online_update', 'coordinator_direct')
        if temp is not None:
            return True, temp
        holder = self.mutation_token.holder()
        return bool(holder is not None and holder.get('owner') == 'online_update'), None

    def quiesce(self, *, token=None):
        allowed, temp = self._enter_mutation_guard(token)
        if not allowed:
            return False
        try:
            if not self.admission.close() or self.busy():return False
            self.stop_workers()
            # A bounded join is never interpreted as proof that a writer finished.
            return not any(worker.is_alive() for worker in getattr(self.app.state, 'update_workers', []))
        finally:
            if temp is not None:
                self.mutation_token.release(temp)

    def resume(self, *, token=None):
        allowed, temp = self._enter_mutation_guard(token)
        if not allowed:
            return False
        try:
            self.resume_workers()
            self.admission.reopen()
            return True
        finally:
            if temp is not None:
                self.mutation_token.release(temp)
