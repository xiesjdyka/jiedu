import tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from knowledge_bridge.workspace import initialize_workspace
from knowledge_bridge.passage_search import passages
from knowledge_bridge.retrieval import RetrievalService
from knowledge_bridge.search_scopes import search_scope
from knowledge_bridge.source_reading import read_source

class ContextIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.context=initialize_workspace(self.tmp.name)
    def source(self,text,path='03_知识/边界.md'):
        target=self.context.root/path;target.parent.mkdir(parents=True,exist_ok=True);target.write_text(text,'utf-8');return path
    def search(self,query,**kwargs):return search_scope(query,context=self.context,scope='formal',**kwargs)
    def test_redirect_follows_chain_once_and_shares_total_excerpt_budget(self):
        src=self.source('---\nsuperseded_by: 03_知识/B.md\n---\n\nDraftToken FirstToken 初稿。','03_知识/A.md')
        self.source('---\ndocument_role: current_snapshot\nsuperseded_by: 03_知识/C.md\n---\n\nDraftToken 中间版。','03_知识/B.md')
        latest=self.source('---\ndocument_role: current_snapshot\n---\n\n'+('终版。'*81),'03_知识/C.md')
        svc=RetrievalService(self.context,vector_backend=False)
        first=svc.search('FirstToken',mode='keyword',limit=1)['results'][0]
        self.assertEqual(latest,first['source_path'])
        self.assertEqual(src,first['redirected_from'])
        self.assertTrue(read_source(self.context,**first['read'])['content'].startswith(first['excerpt']))
        result=svc.search('DraftToken',mode='keyword',excerpt_budget=256)
        rows=result['results']
        self.assertEqual(latest,rows[0]['source_path'])
        self.assertEqual(1,sum(r['canonical_redirect'] for r in rows))
        self.assertEqual(256,sum(len(r['content']) for r in rows))
        self.assertEqual(256,result['budgets']['returned_characters'])
        self.assertTrue(rows[-1]['excerpt_truncated'])
        self.assertEqual(rows[-1]['content'],rows[-1]['excerpt'])
        self.source('最新正文。'*300,latest)
        row=svc.search('DraftToken',mode='keyword',limit=1,excerpt_budget=256)['results'][0]
        self.assertEqual(latest,row['source_path'])
        self.assertEqual(256,len(row['content']))
        self.assertTrue(row['excerpt_truncated'])

    def test_broken_cyclic_and_filtered_chains_do_not_promote_intermediate_pages(self):
        src=self.source('---\ndocument_role: current_snapshot\nsuperseded_by: 03_知识/B.md\n---\n\nOnlyToken 旧版。','03_知识/sub/A.md')
        svc=RetrievalService(self.context,vector_backend=False)
        for dest in (src,'03_知识/missing.md'):
            self.source(f'---\nsuperseded_by: {dest}\n---\n\n中间版。','03_知识/B.md')
            row=svc.search('OnlyToken',mode='keyword',limit=1)['results'][0]
            self.assertEqual(src,row['source_path'])
            self.assertEqual('historical_explicit',row['temporal_status'])
        self.source('新版本。','03_知识/B.md')
        row=svc.search('OnlyToken',mode='keyword',folder='03_知识/sub',limit=1)['results'][0]
        self.assertEqual(src,row['source_path'])

    def test_vector_source_rechecked_before_scan_budget_in_formal_and_evidence(self):
        for scope,folder in [('formal','03_知识'),('evidence','90_原始档案')]:
            self.source('无关文字。',folder+'/a.md')
            target=self.source('本次选定蓝色封面。',folder+'/z.md')
            hits=[{'source_path':'99_收件箱/x.md','content':'不在范围内'},
                  {'source_path':target,'content':'本次选定蓝色封面。'}]
            with self.subTest(scope=scope), patch('knowledge_bridge.passage_search.MAX_FILES',1):
                result=search_scope('版式',scope,context=self.context,vector_hits=hits,requested_mode='vector')
                self.assertEqual(1,result['vector_matched_passages'])
                self.assertEqual(target,result['results'][0]['source_path'])
                self.assertFalse(result['scan']['complete'])
                self.source('文件已改动。',target)
                stale=search_scope('版式',scope,context=self.context,vector_hits=hits,requested_mode='vector')
                self.assertEqual([],stale['results'])

    def test_actual_negation_quote_excerpt_and_pinned_read_agree(self):
        text='# 隐私与外部AI边界\n\n本地知识默认采用最小必要外发原则。\n\n不因为：\n\n> “AI可能有用”\n\n就把整个Vault发给外部模型。\n\n外部AI只获得当前任务真正需要的知识。'
        source=self.source(text)
        for vector in ([],[{'source_path':source,'content':'就把整个Vault发给外部模型。'}]):
            result=self.search('整个Vault发给外部模型',vector_hits=vector,requested_mode='vector' if vector else 'keyword')
            hit=result['results'][0]
            self.assertIn('不因为：',hit['content']);self.assertIn('“AI可能有用”',hit['excerpt'])
            self.assertEqual(hit['content'],hit['excerpt'])
            self.assertEqual(5,hit['position']['line_start'])
            read=read_source(self.context,**hit['read'])
            self.assertTrue(read['content'].startswith('不因为：'))
            self.assertEqual((self.context.root/source).read_bytes()[hit['position']['byte_start']:hit['position']['byte_end']].decode().strip(),hit['content'])
            self.assertFalse(hit['support']['answer_supported'])
        (self.context.root/source).write_text(text+'\n修改。','utf-8')
        with self.assertRaises(Exception):read_source(self.context,**hit['read'])
    def test_conditions_lists_and_quote_survive_layout(self):
        source=self.source('# 发送\n\n只有满足：\n\n- 客户身份已核对\n- 负责人已确认\n\n才可以把回复发送给客户。\n\n## 另一个章节\n\n直接发送历史草稿。')
        hit=self.search('回复发送给客户',limit=1)['results'][0]
        self.assertIn('只有满足：',hit['content']);self.assertIn('负责人已确认',hit['content'])
        self.assertNotIn('历史草稿',hit['content'])
        self.assertNotIn('历史草稿',list(passages((self.context.root/source).read_text('utf-8')))[0]['text'])
    def test_long_condition_stays_at_read_anchor_and_honors_budget(self):
        self.source('# 长条件\n\n未经确认，不得因为：\n\n> '+('补充说明。'*1800)+'\n\n就自动发送客户回复。')
        result=self.search('自动发送客户回复',limit=1,excerpt_budget=180)
        hit=result['results'][0]
        self.assertTrue(hit['content'].startswith('未经确认，不得因为：'))
        self.assertTrue(hit['excerpt_truncated']);self.assertLessEqual(len(hit['content']),180)
        self.assertLessEqual(result['budgets']['returned_characters'],180)
        page=read_source(self.context,**hit['read']);self.assertTrue(page['content'].startswith('未经确认'))
        self.assertTrue(page['next_cursor'])
    def test_raw_messages_keep_roles_and_do_not_merge_across_speakers(self):
        self.source('# 对话\n\n## MESSAGE a1｜ASSISTANT\n\n如果需要：\n\n> 我猜可以直接发送。\n\n## MESSAGE u1｜USER\n\n不可以直接发送，必须由我确认。',path='90_原始档案/ChatGPT/发送/01_对话/conversation.md')
        result=search_scope('不可以直接发送',context=self.context,scope='evidence',limit=1)
        hit=result['results'][0];self.assertEqual('u1',hit['message_id']);self.assertEqual('USER',hit['role'])
        self.assertNotIn('我猜',hit['content'])
        prior=hit['context']['messages'][0];self.assertEqual('ASSISTANT',prior['role']);self.assertEqual('a1',prior['message_id'])

    def test_terms_soft_stop_words_and_long_query_tail_keywords(self):
        from knowledge_bridge.passage_search import terms
        from knowledge_bridge.search_scopes import rebuild_scope_stable, workspace_candidates

        # 1. Stop word "现在" inside "实现在线" must NOT shred the phrase
        t_online = terms('实现在线')
        self.assertIn('实现在线', t_online)
        self.assertNotIn('现在', t_online)
        src = self.source('# 同步方案\n\n新版本已经实现在线同步，支持断点续传。', '03_知识/在线同步.md')
        res = self.search('实现在线', limit=3)
        self.assertEqual([src], [r['source_path'] for r in res['results']])

        # 2. Pure stop-word queries must degrade softly and never produce empty terms
        for stop_q in ('采用', '还是', '采用 还是', '为什么'):
            q_terms = terms(stop_q)
            self.assertTrue(q_terms, f'expected non-empty terms for {stop_q!r}')
        self.source('# 选型记录\n\n决定采用新格式还是旧格式需要评审。', '03_知识/选型.md')
        self.assertTrue(self.search('采用', limit=3)['results'])
        self.assertTrue(self.search('还是', limit=3)['results'])

        # 3. Long Chinese query tail keywords must survive workspace_candidates[:12]
        note = self.context.root / 'Notes' / 'matrix.md'
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text('# 尾词验证\n\n核心网关最终落地星辰矩阵协议。\n', encoding='utf-8')
        self.assertTrue(rebuild_scope_stable('workspace', self.context)['stable_snapshot'])
        long_q = '前面讨论过很多旧版桌面端兼容性和历史遗留数据迁移背景说明之后最终确认启用星辰矩阵'
        top12 = [w for w in terms(long_q) if len(w) >= 2][:12]
        self.assertTrue(any('星辰矩阵' in w or '矩阵' in w for w in top12), f'tail keyword missing from top12: {top12}')
        cands = workspace_candidates(self.context, long_q)
        self.assertIn(note.resolve(), [p.resolve() for p in cands])

    def test_vector_hit_relocation_handles_redaction_and_long_formal_and_evidence_chunks(self):
        from knowledge_bridge.redaction import redact_secrets

        # 1. Redaction mismatch between raw file on disk and redacted LanceDB vector chunk
        raw_secret = '部署节点配置说明：password: SuperSecret98765 用于验证单向脱敏重定位。'
        secret_src = self.source('# 凭据配置\n\n' + raw_secret, '03_知识/凭据说明.md')
        redacted_vec = redact_secrets(raw_secret)
        self.assertNotEqual(raw_secret, redacted_vec)
        res_redacted = self.search(
            '无关语义词',
            vector_hits=[{'source_path': secret_src, 'content': redacted_vec}],
            requested_mode='vector',
        )
        self.assertEqual(1, res_redacted['vector_matched_passages'])
        self.assertEqual([secret_src], [r['source_path'] for r in res_redacted['results']])

        # 2. Long formal paragraph (>1800 chars) split into a smaller vector chunk
        prefix = '正式长段前半部分背景说明。' * 80
        mid_chunk = '关键架构裁决锚点：采用不可变快照与版本号校验，彻底消除跨线程读写撕裂问题。' * 8
        suffix = '正式长段后半部分补充条款。' * 80
        long_para = prefix + mid_chunk + suffix
        self.assertGreater(len(long_para), 1800)
        long_src = self.source('# 长段文档\n\n' + long_para, '03_知识/长段规范.md')
        res_long_formal = self.search(
            '无关语义词',
            vector_hits=[{'source_path': long_src, 'content': mid_chunk}],
            requested_mode='vector',
        )
        self.assertEqual(1, res_long_formal['vector_matched_passages'])
        self.assertEqual([long_src], [r['source_path'] for r in res_long_formal['results']])

        # 3. Long evidence message (>=1400 chars) split into smaller evidence vector slice
        ev_prefix = '长证据消息开篇上下文铺垫内容。\n' * 60
        ev_slice = '证据中段核心结论：经过压测确认证据选集改为集合查祖先从五秒降至毫秒级。' * 6
        ev_suffix = '\n长证据消息收尾补充记录。' * 40
        ev_body = ev_prefix + ev_slice + ev_suffix
        self.assertGreater(len(ev_body), 1400)
        ev_src = self.source(
            '# 压测对话\n\n## MESSAGE m1｜USER\n\n' + ev_body,
            '90_原始档案/Codex/压测/01_对话/conversation.md',
        )
        res_ev = search_scope(
            '无关语义词',
            'evidence',
            context=self.context,
            vector_hits=[{'source_path': ev_src, 'content': ev_slice}],
            requested_mode='vector',
        )
        self.assertEqual(1, res_ev['vector_matched_passages'])
        self.assertEqual([ev_src], [r['source_path'] for r in res_ev['results']])

        # 4. Short vector snippet (<24 chars) must NOT falsely reverse-match unrelated huge paragraph
        res_short = self.search(
            '无关语义词',
            vector_hits=[{'source_path': long_src, 'content': '关键架构裁决锚点'}],
            requested_mode='vector',
        )
        self.assertEqual(0, res_short['vector_matched_passages'])
        self.assertEqual([], res_short['results'])

        # 5. Pure keyword search (no vector hits) must skip _norm_for_vector completely
        from knowledge_bridge import passage_search
        with patch.object(passage_search, '_norm_for_vector', side_effect=AssertionError('must skip _norm_for_vector when no vector hits')):
            res_kw = self.search('关键架构裁决锚点', requested_mode='keyword')
        self.assertEqual([long_src], [r['source_path'] for r in res_kw['results']])

if __name__=='__main__':unittest.main()
