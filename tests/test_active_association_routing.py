"""Offline synthetic regression tests for active-association conditional routing.

Covers:
1. Optional YAML frontmatter parsing (scalar, inline list, block list, dedup) for 03_知识/ only.
2. Zero-keyword trigger recall and exact source_reading continuation.
3. Unrelated topic & ASCII word-boundary false-reminder prevention, plus project/folder scoping.
4. not_when condition-flip suppression (trigger-only) and demotion + explicit flag (literal hit).
5. Pure keyword degradation retaining zero-term one-hop ontology passages with sane ranking.
6. 100% deterministic rebuild after deleting .jiedu derived caches and indices.
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge_bridge import knowledge_entities as ke
from knowledge_bridge import passage_search
from knowledge_bridge.knowledge_entities import KnowledgeEntities
from knowledge_bridge.retrieval import RetrievalService
from knowledge_bridge.search_scopes import rebuild_all
from knowledge_bridge.source_reading import read_source
from knowledge_bridge.workspace import initialize_workspace


class ActiveAssociationRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = initialize_workspace(Path(self.tmp.name) / "vault")

    def _write_md(self, rel: str, content: str) -> Path:
        path = self.context.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_frontmatter_optional_fields_scalar_inline_block_dedup_and_layer_scope(self):
        self._write_md(
            "03_知识/标量卡.md",
            "---\n"
            "entity_id: ent-scalar\n"
            "entity_name: 标量方法卡\n"
            "triggers: 502报错, 网关超时, 502报错\n"
            "applies_when: 单机本地调试\n"
            "not_when: 生产环境\n"
            "---\n# 标量卡\n\n核对上游监听地址。\n",
        )
        self._write_md(
            "03_知识/行内列表卡.md",
            "---\n"
            "triggers: [缓存雪崩, \"\", 热点Key, 缓存雪崩]\n"
            "applies_when: [高并发读场景, 高并发读场景]\n"
            "not_when: [离线批处理, \"\"]\n"
            "---\n# 行内列表卡\n\n启用互斥锁与随机过期时间。\n",
        )
        self._write_md(
            "03_知识/块列表卡.md",
            "---\n"
            "triggers:\n"
            "  - CI\n"
            "  - ci\n"
            "  - \"\"\n"
            "  - 端口冲突\n"
            "applies_when:\n"
            "  - Windows 本地构建\n"
            "  - Windows 本地构建\n"
            "not_when:\n"
            "  - Linux 容器\n"
            "  - 只读检查\n"
            "---\n# 块列表卡\n\n排查端口占用并清理残留进程。\n",
        )
        self._write_md(
            "03_知识/普通文档.md",
            "# 普通文档\n\n没有声明任何触发条件字段的常规笔记。\n",
        )
        self._write_md(
            "02_项目/海港/当前状态.md",
            "---\n"
            "triggers: [502报错]\n"
            "applies_when: [不应生效]\n"
            "not_when: [不应生效]\n"
            "---\n# 海港\n\n海港项目当前正常。\n",
        )

        entities = KnowledgeEntities(self.context)

        scalar = entities.document_info("03_知识/标量卡.md")
        self.assertEqual(["502报错", "网关超时"], scalar["triggers"])
        self.assertEqual(["单机本地调试"], scalar["applies_when"])
        self.assertEqual(["生产环境"], scalar["not_when"])
        ent_pub = entities.public(entities.resolve(name="标量方法卡"))
        self.assertEqual(["502报错", "网关超时"], ent_pub["triggers"])
        self.assertEqual(["单机本地调试"], ent_pub["applies_when"])
        self.assertEqual(["生产环境"], ent_pub["not_when"])

        inline = entities.document_info("03_知识/行内列表卡.md")
        self.assertEqual(["缓存雪崩", "热点Key"], inline["triggers"])
        self.assertEqual(["高并发读场景"], inline["applies_when"])
        self.assertEqual(["离线批处理"], inline["not_when"])

        block = entities.document_info("03_知识/块列表卡.md")
        self.assertEqual(["CI", "端口冲突"], block["triggers"])
        self.assertEqual(["Windows 本地构建"], block["applies_when"])
        self.assertEqual(["Linux 容器", "只读检查"], block["not_when"])

        plain = entities.document_info("03_知识/普通文档.md")
        self.assertEqual([], plain["triggers"])
        self.assertEqual([], plain["applies_when"])
        self.assertEqual([], plain["not_when"])

        non_knowledge = entities.document_info("02_项目/海港/当前状态.md")
        self.assertEqual([], non_knowledge["triggers"])
        self.assertEqual([], non_knowledge["applies_when"])
        self.assertEqual([], non_knowledge["not_when"])

    def test_zero_keyword_trigger_recall_and_source_read_exactness(self):
        self._write_md(
            "03_知识/网关排障卡.md",
            "---\n"
            "triggers:\n"
            "  - 502报错\n"
            "  - 网关超时\n"
            "applies_when:\n"
            "  - 反向代理架构\n"
            "not_when:\n"
            "  - 纯静态页面\n"
            "---\n"
            "# 上游连接排障\n\n"
            "核对上游服务监听地址与连接池空闲阈值，必要时调大读取超时。\n",
        )
        svc = RetrievalService(self.context, vector_backend=False)
        res = svc.search("遇到502报错怎么查", mode="keyword", scope="formal")

        self.assertEqual(["03_知识/网关排障卡.md"], res["ontology_routing"]["triggered_paths"])
        self.assertEqual([], res["ontology_routing"]["suppressed_triggers"])
        self.assertEqual(1, len(res["results"]))
        hit = res["results"][0]
        self.assertEqual("03_知识/网关排障卡.md", hit["source_path"])
        self.assertGreater(hit["score"], 0)
        self.assertEqual(["502报错", "网关超时"], hit["triggers"])
        self.assertEqual(["反向代理架构"], hit["applies_when"])
        self.assertEqual(["纯静态页面"], hit["not_when"])
        self.assertEqual("triggered", hit["condition_match"]["status"])
        self.assertEqual(["502报错"], hit["condition_match"]["matched_triggers"])
        self.assertFalse(hit["condition_match"]["excluded_by_not_when"])

        opened = read_source(self.context, hit["source_path"], hit["chunk_id"])
        self.assertIn("连接池空闲阈值", opened["content"])

    def test_unrelated_topic_prevents_false_reminder_and_respects_ascii_word_boundary(self):
        self._write_md(
            "03_知识/构建排障卡.md",
            "---\n"
            "triggers: [CI, git, 证书过期]\n"
            "applies_when: [持续集成环境]\n"
            "---\n"
            "# 构建异常排查\n\n"
            "核对构建机时钟同步与私有依赖镜像源。\n",
        )
        self._write_md(
            "02_项目/海港/当前状态.md",
            "# 海港\n\n海港项目报表采用 TSV 导出。\n",
        )
        svc = RetrievalService(self.context, vector_backend=False)

        unrelated = svc.search("周末去植物园散步带什么", mode="keyword", scope="formal")
        self.assertEqual([], unrelated["results"])
        self.assertEqual([], unrelated["ontology_routing"]["triggered_paths"])

        # "ci" inside "special" and "git" inside "digital" must NOT trigger.
        trap = svc.search("special digital design", mode="keyword", scope="formal")
        self.assertEqual([], trap["results"])
        self.assertEqual([], trap["ontology_routing"]["triggered_paths"])

        # Genuine ASCII word boundary inside Chinese sentence MUST trigger.
        valid = svc.search("CI流水线失败怎么排查", mode="keyword", scope="formal")
        self.assertEqual(["03_知识/构建排障卡.md"], [r["source_path"] for r in valid["results"]])
        self.assertEqual(["CI"], valid["results"][0]["condition_match"]["matched_triggers"])

        # Explicit project filter must not leak unrelated 03_知识 trigger cards.
        scoped = svc.search("CI 报表导出", mode="keyword", scope="formal", project="海港")
        self.assertTrue(all(r["source_path"].startswith("02_项目/海港/") for r in scoped["results"]))
        self.assertEqual([], scoped["ontology_routing"]["triggered_paths"])

    def test_not_when_condition_flip_suppresses_auto_trigger_and_demotes_literal_hit(self):
        # 1. Pure trigger cards (zero body overlap with query) flipping on single vs cluster mode.
        self._write_md(
            "03_知识/单机存储迁移.md",
            "---\n"
            "triggers: [迁移流程]\n"
            "applies_when: [单机模式]\n"
            "not_when: [集群模式]\n"
            "---\n"
            "# 单机方案\n\n"
            "先执行脱机备份并校验磁盘文件哈希。\n",
        )
        self._write_md(
            "03_知识/集群存储迁移.md",
            "---\n"
            "triggers: [迁移流程]\n"
            "applies_when: [集群模式]\n"
            "not_when: [单机模式]\n"
            "---\n"
            "# 集群方案\n\n"
            "同步主从复制位点并按批次滚动切流。\n",
        )

        svc = RetrievalService(self.context, vector_backend=False)
        single_res = svc.search("单机模式下的迁移流程", mode="keyword", scope="formal")
        self.assertEqual(["03_知识/单机存储迁移.md"], [r["source_path"] for r in single_res["results"]])
        self.assertEqual("applicable", single_res["results"][0]["condition_match"]["status"])
        self.assertFalse(single_res["results"][0]["condition_match"]["excluded_by_not_when"])
        self.assertEqual(1, len(single_res["ontology_routing"]["suppressed_triggers"]))
        sup_cluster = single_res["ontology_routing"]["suppressed_triggers"][0]
        self.assertEqual("03_知识/集群存储迁移.md", sup_cluster["path"])
        self.assertTrue(sup_cluster["excluded_by_not_when"])
        self.assertEqual(["单机模式"], sup_cluster["matched_not_when"])

        # Flip condition -> cluster mode activates cluster card and suppresses single card.
        cluster_res = svc.search("集群模式下的迁移流程", mode="keyword", scope="formal")
        self.assertEqual(["03_知识/集群存储迁移.md"], [r["source_path"] for r in cluster_res["results"]])
        self.assertEqual("applicable", cluster_res["results"][0]["condition_match"]["status"])
        self.assertFalse(cluster_res["results"][0]["condition_match"]["excluded_by_not_when"])
        self.assertEqual(1, len(cluster_res["ontology_routing"]["suppressed_triggers"]))
        sup_single = cluster_res["ontology_routing"]["suppressed_triggers"][0]
        self.assertEqual("03_知识/单机存储迁移.md", sup_single["path"])
        self.assertTrue(sup_single["excluded_by_not_when"])
        self.assertEqual(["集群模式"], sup_single["matched_not_when"])

        # 2. Literal body hit with not_when must still be demoted and explicitly marked excluded.
        self._write_md(
            "03_知识/开发调试重置.md",
            "---\n"
            "triggers: [重建库表]\n"
            "applies_when: [本地开发]\n"
            "not_when: [生产环境]\n"
            "---\n"
            "# 开发重置\n\n"
            "直接清空数据目录并重建库表，重复说明重建库表步骤以测试词频。\n",
        )
        self._write_md(
            "03_知识/生产无损变更.md",
            "---\n"
            "triggers: [重建库表]\n"
            "applies_when: [生产环境]\n"
            "not_when: [本地开发]\n"
            "---\n"
            "# 生产变更\n\n"
            "通过双写影子表完成重建库表。\n",
        )

        prod_res = svc.search("生产环境如何重建库表", mode="keyword", scope="formal", limit=5)
        paths = [r["source_path"] for r in prod_res["results"]]
        self.assertEqual("03_知识/生产无损变更.md", paths[0])
        self.assertIn("03_知识/开发调试重置.md", paths)
        prod_row = prod_res["results"][0]
        dev_row = next(r for r in prod_res["results"] if r["source_path"] == "03_知识/开发调试重置.md")
        self.assertFalse(prod_row["condition_match"]["excluded_by_not_when"])
        self.assertEqual("applicable", prod_row["condition_match"]["status"])
        self.assertTrue(dev_row["condition_match"]["excluded_by_not_when"])
        self.assertEqual("excluded_by_not_when", dev_row["condition_match"]["status"])
        self.assertEqual(["生产环境"], dev_row["condition_match"]["matched_not_when"])
        self.assertGreater(prod_row["score"], dev_row["score"])

    def test_pure_keyword_degradation_retains_zero_term_one_hop_passage_with_sane_score(self):
        self._write_md(
            "03_知识/离线打包工具.md",
            "---\n"
            "entity_id: ent-packer\n"
            "entity_name: 确定性打包器\n"
            "kind: tool\n"
            "---\n"
            "# 确定性打包器\n\n"
            "校验二进制完整性并生成脱机安装清单。\n",
        )
        self._write_md(
            "02_项目/极光系统/当前状态.md",
            "---\n"
            "entity_id: ent-aurora\n"
            "entity_name: 极光系统\n"
            "document_role: current_snapshot\n"
            "related:\n"
            "  - target: 03_知识/离线打包工具.md\n"
            "    relation: uses\n"
            "---\n"
            "# 极光系统\n\n"
            "极光系统当前已完成验收准备。\n",
        )

        svc = RetrievalService(self.context, vector_backend=False)
        res = svc.search("极光系统", mode="keyword", scope="formal", limit=5)
        self.assertEqual(["03_知识/离线打包工具.md"], res["ontology_routing"]["one_hop_paths"])
        paths = [r["source_path"] for r in res["results"]]
        self.assertEqual("02_项目/极光系统/当前状态.md", paths[0])
        self.assertIn("03_知识/离线打包工具.md", paths)

        direct_row = res["results"][0]
        hop_row = next(r for r in res["results"] if r["source_path"] == "03_知识/离线打包工具.md")
        self.assertGreater(hop_row["score"], 0)
        self.assertLess(hop_row["score"], direct_row["score"])
        self.assertIn("脱机安装清单", read_source(self.context, hop_row["source_path"], hop_row["chunk_id"])["content"])

    def test_delete_jiedu_derived_indices_rebuilds_deterministically(self):
        self._write_md(
            "03_知识/网关排障卡.md",
            "---\n"
            "triggers: [502报错, 网关超时]\n"
            "applies_when: [反向代理架构]\n"
            "not_when: [直连静态页]\n"
            "---\n"
            "# 上游连接排障\n\n"
            "核对上游监听地址与超时阈值。\n",
        )
        self._write_md(
            "03_知识/离线打包工具.md",
            "# 确定性打包器\n\n生成脱机安装清单。\n",
        )
        self._write_md(
            "02_项目/极光系统/当前状态.md",
            "---\n"
            "entity_name: 极光系统\n"
            "related:\n"
            "  - target: 03_知识/离线打包工具.md\n"
            "    relation: uses\n"
            "---\n"
            "# 极光系统\n\n"
            "极光系统当前运行稳定。\n",
        )

        def snapshot():
            entities = KnowledgeEntities(self.context)
            entities.rebuild(write_cache=True)
            rebuild_all(self.context)
            svc = RetrievalService(self.context, vector_backend=False)
            r_trigger = svc.search("遇到502报错怎么办", mode="keyword", scope="formal")
            r_flip = svc.search("直连静态页遇到502报错", mode="keyword", scope="formal")
            r_hop = svc.search("极光系统", mode="keyword", scope="formal")
            return {
                "documents": entities.documents,
                "trigger_paths": [r["source_path"] for r in r_trigger["results"]],
                "trigger_scores": [r["score"] for r in r_trigger["results"]],
                "trigger_conds": [r.get("condition_match") for r in r_trigger["results"]],
                "flip_paths": [r["source_path"] for r in r_flip["results"]],
                "flip_suppressed": r_flip["ontology_routing"]["suppressed_triggers"],
                "hop_paths": [r["source_path"] for r in r_hop["results"]],
                "hop_scores": [r["score"] for r in r_hop["results"]],
            }

        before = snapshot()
        # Delete derived caches & indices completely, plus clear in-process ontology cache.
        shutil.rmtree(self.context.indices)
        ontology_cache = self.context.state / "knowledge-ontology.json"
        if ontology_cache.exists():
            ontology_cache.unlink()
        with ke._ONTOLOGY_LOCK:
            ke._ONTOLOGY_CACHE.clear()

        after = snapshot()
        self.assertEqual(before, after)

    def test_yaml_frontmatter_colons_quoted_commas_and_inline_comments(self):
        self._write_md(
            "03_知识/冒号与引号卡.md",
            "---\n"
            "triggers: # block list with unquoted colons\n"
            "  - port:8080 # local port\n"
            "  - http://localhost:3000\n"
            "  - HTTP 502: Bad Gateway\n"
            "applies_when: [\"单机, 调试\", \"离线模式\"] # inline comment\n"
            "not_when:\n"
            "  - env:prod # production tag\n"
            "aliases:\n"
            "  - 服务:8080\n"
            "---\n"
            "# 端口与网关排障\n\n"
            "确认本地监听配置与上游健康状态。\n",
        )
        self._write_md(
            "03_知识/带引号标量卡.md",
            "---\n"
            "triggers: \"502, Bad Gateway\" # single quoted scalar must not split\n"
            "applies_when: \"内网, 反代场景\" # keep intact\n"
            "not_when: \"只读, 演练环境\"\n"
            "---\n"
            "# 网关短语排障\n\n"
            "检查反向代理缓冲与连接保活设置。\n",
        )
        self._write_md(
            "03_知识/行内引号逗号卡.md",
            "---\n"
            "triggers: [\"502, Bad Gateway\", \"timeout\"] # trailing comment\n"
            "---\n"
            "# 超时排障\n\n"
            "核对请求超时阈值。\n",
        )
        self._write_md(
            "02_项目/海港/当前状态.md",
            "---\n"
            "entity_name: 海港\n"
            "related:\n"
            "  - target: 03_知识/冒号与引号卡.md # dict edge preserved\n"
            "    relation: uses\n"
            "---\n"
            "# 海港\n\n海港项目运行中。\n",
        )

        entities = KnowledgeEntities(self.context)
        colon_doc = entities.document_info("03_知识/冒号与引号卡.md")
        self.assertEqual(
            ["port:8080", "http://localhost:3000", "HTTP 502: Bad Gateway"],
            colon_doc["triggers"],
        )
        self.assertEqual(["单机, 调试", "离线模式"], colon_doc["applies_when"])
        self.assertEqual(["env:prod"], colon_doc["not_when"])

        quoted_scalar = entities.document_info("03_知识/带引号标量卡.md")
        self.assertEqual(["502, Bad Gateway"], quoted_scalar["triggers"])
        self.assertEqual(["内网, 反代场景"], quoted_scalar["applies_when"])
        self.assertEqual(["只读, 演练环境"], quoted_scalar["not_when"])

        inline_quoted = entities.document_info("03_知识/行内引号逗号卡.md")
        self.assertEqual(["502, Bad Gateway", "timeout"], inline_quoted["triggers"])

        # Verify related dict block list still parses cleanly alongside _STRING_LIST_KEYS.
        harbor_doc = entities.document_info("02_项目/海港/当前状态.md")
        self.assertEqual(1, len(harbor_doc["related"]))
        self.assertEqual("03_知识/冒号与引号卡.md", harbor_doc["related"][0]["path"])
        self.assertEqual("uses", harbor_doc["related"][0]["relation"])

        svc = RetrievalService(self.context, vector_backend=False)
        for q in ("排查 port:8080 失败", "访问 http://localhost:3000 报错", "收到 HTTP 502: Bad Gateway"):
            r = svc.search(q, mode="keyword", scope="formal")
            self.assertIn("03_知识/冒号与引号卡.md", [x["source_path"] for x in r["results"]], q)
        # Quoted scalar must NOT trigger on just "502" alone (proves it was not split on comma).
        r_partial = svc.search("只提到了502数字", mode="keyword", scope="formal")
        self.assertNotIn("03_知识/带引号标量卡.md", [x["source_path"] for x in r_partial["results"]])
        r_full = svc.search("收到 502, Bad Gateway 错误", mode="keyword", scope="formal")
        self.assertIn("03_知识/带引号标量卡.md", [x["source_path"] for x in r_full["results"]])
        # Block-list not_when with colon suppresses trigger cleanly.
        r_sup = svc.search("env:prod 下排查 port:8080", mode="keyword", scope="formal")
        self.assertNotIn("03_知识/冒号与引号卡.md", [x["source_path"] for x in r_sup["results"]])
        self.assertTrue(
            any(
                item["path"] == "03_知识/冒号与引号卡.md" and item["matched_not_when"] == ["env:prod"]
                for item in r_sup["ontology_routing"]["suppressed_triggers"]
            )
        )

    def test_fallback_candidates_do_not_pollute_seen_for_later_real_hit(self):
        self._write_md(
            "03_知识/重复段卡.md",
            "---\n"
            "triggers: [服务异常]\n"
            "---\n"
            "# 概述\n\n"
            "检查本地配置并核对状态。\n\n"
            "# 精准命中章节\n\n"
            "检查本地配置并核对状态。\n",
        )
        svc = RetrievalService(self.context, vector_backend=False)
        res = svc.search("服务异常 精准命中章节", mode="keyword", scope="formal")
        self.assertEqual(1, len(res["results"]))
        hit = res["results"][0]
        self.assertEqual("精准命中章节", hit["section_title"])
        self.assertTrue(hit["matched_terms"])

    def test_vector_mode_scales_excluded_not_when_score_and_ranking(self):
        excluded_path = self._write_md(
            "03_知识/开发方案.md",
            "---\n"
            "applies_when: [本地开发]\n"
            "not_when: [生产环境]\n"
            "---\n"
            "# 开发重置\n\n"
            "清空本地缓存目录并重初始化。\n",
        )
        applicable_path = self._write_md(
            "03_知识/生产方案.md",
            "---\n"
            "applies_when: [生产环境]\n"
            "not_when: [本地开发]\n"
            "---\n"
            "# 生产变更\n\n"
            "执行无损双写切换并校验完整性。\n",
        )
        vector_hits = [
            {"source_path": "03_知识/开发方案.md", "content": "清空本地缓存目录并重初始化。"},
            {"source_path": "03_知识/生产方案.md", "content": "执行无损双写切换并校验完整性。"},
        ]
        res = passage_search.search(
            "生产环境如何变更",
            "formal",
            self.context,
            [excluded_path, applicable_path],
            vector_hits=vector_hits,
            requested_mode="vector",
            limit=5,
        )
        self.assertEqual(["03_知识/生产方案.md", "03_知识/开发方案.md"], [r["source_path"] for r in res["results"]])
        applicable_row, excluded_row = res["results"][0], res["results"][1]
        self.assertFalse(applicable_row["condition_match"]["excluded_by_not_when"])
        self.assertTrue(excluded_row["condition_match"]["excluded_by_not_when"])
        self.assertGreater(applicable_row["score"], excluded_row["score"])

    def test_folder_filter_excludes_out_of_folder_one_hop_paths(self):
        self._write_md(
            "03_知识/离线打包工具.md",
            "# 打包器\n\n生成脱机安装清单。\n",
        )
        self._write_md(
            "02_项目/极光系统/当前状态.md",
            "---\n"
            "entity_name: 极光系统\n"
            "related:\n"
            "  - target: 03_知识/离线打包工具.md\n"
            "    relation: uses\n"
            "---\n"
            "# 极光系统\n\n极光系统运行稳定。\n",
        )
        svc = RetrievalService(self.context, vector_backend=False)
        unfiltered = svc.search("极光系统", mode="keyword", scope="formal")
        self.assertEqual(["03_知识/离线打包工具.md"], unfiltered["ontology_routing"]["one_hop_paths"])

        filtered = svc.search("极光系统", mode="keyword", scope="formal", folder="02_项目")
        self.assertEqual([], filtered["ontology_routing"]["one_hop_paths"])
        self.assertTrue(all(r["source_path"].startswith("02_项目/") for r in filtered["results"]))

    def test_large_vault_prioritizes_triggered_and_one_hop_before_scan_budget(self):
        for i in range(15):
            self._write_md(f"02_项目/填充项目/文档_{i:02d}.md", f"# 文档{i}\n\n普通项目说明内容。\n")
        self._write_md(
            "02_项目/极光系统/当前状态.md",
            "---\n"
            "entity_name: 极光系统\n"
            "related:\n"
            "  - target: 03_知识/zzz_一跳工具.md\n"
            "    relation: uses\n"
            "---\n"
            "# 极光系统\n\n极光系统状态正常。\n",
        )
        self._write_md(
            "03_知识/zzz_一跳工具.md",
            "# 离线工具\n\n用于生成校验清单。\n",
        )
        self._write_md(
            "03_知识/zzz_触发排障卡.md",
            "---\n"
            "triggers: [502报错]\n"
            "---\n"
            "# 网关排障\n\n检查上游监听端口。\n",
        )
        extra_excluded = self._write_md(
            "03_知识/zzz_未入队触发卡.md",
            "---\n"
            "triggers: [502报错]\n"
            "---\n"
            "# 队外卡\n\n不应被越界加入扫描队列。\n",
        )

        svc = RetrievalService(self.context, vector_backend=False)
        with patch.object(passage_search, "MAX_FILES", 5):
            res_trig = svc.search("遇到502报错怎么查", mode="keyword", scope="formal", limit=5)
            self.assertIn("03_知识/zzz_触发排障卡.md", [r["source_path"] for r in res_trig["results"]])
            self.assertFalse(res_trig["scan"]["complete"])
            self.assertGreaterEqual(res_trig["scan"]["omitted"].get("scan_budget", 0), 1)

            res_hop = svc.search("极光系统", mode="keyword", scope="formal", limit=5)
            self.assertIn("03_知识/zzz_一跳工具.md", [r["source_path"] for r in res_hop["results"]])

        # Verify prioritization never injects files outside the caller-provided queue.
        subset = [self.context.root / "03_知识/zzz_触发排障卡.md"]
        res_subset = passage_search.search("遇到502报错怎么查", "formal", self.context, subset, limit=5)
        self.assertEqual(["03_知识/zzz_触发排障卡.md"], [r["source_path"] for r in res_subset["results"]])
        self.assertTrue(extra_excluded.is_file())

    def test_canonical_redirect_does_not_pin_excluded_replacement(self):
        self._write_md(
            "03_知识/旧版策略.md",
            "---\n"
            "document_role: historical_record\n"
            "superseded_by: 03_知识/新版策略.md\n"
            "superseded_reason: 切换为实验快速模式\n"
            "---\n"
            "# 旧版策略\n\n"
            "旧版策略采用保守全量校验。\n",
        )
        self._write_md(
            "03_知识/新版策略.md",
            "---\n"
            "document_role: knowledge\n"
            "supersedes: 03_知识/旧版策略.md\n"
            "applies_when: [本地调试]\n"
            "not_when: [生产环境]\n"
            "---\n"
            "# 新版策略\n\n"
            "新版策略跳过部分慢速检查以加速调试。\n",
        )
        svc = RetrievalService(self.context, vector_backend=False)

        normal = svc.search("保守全量校验", mode="keyword", scope="formal", limit=3)
        self.assertEqual("03_知识/新版策略.md", normal["results"][0]["source_path"])
        self.assertTrue(normal["results"][0]["canonical_redirect"])
        self.assertEqual(1, len(normal["ontology_routing"]["superseded_redirects"]))

        prod = svc.search("生产环境 保守全量校验", mode="keyword", scope="formal", limit=3)
        self.assertEqual("03_知识/旧版策略.md", prod["results"][0]["source_path"])
        self.assertFalse(prod["results"][0]["canonical_redirect"])
        self.assertEqual([], prod["ontology_routing"]["superseded_redirects"])

    def test_hybrid_rrf_preserves_trigger_guaranteed_slots_and_temporal_weights(self):
        # 8 same-topic regular notes + 3 active trigger cards + 1 excluded trigger card
        vector_hits = []
        for i in range(8):
            rel = f"02_项目/蓝绿演示/笔记_{i:02d}.md"
            body = f"蓝绿发布回滚演练记录 {i}，包含完整流量切换检查项与回滚步骤。"
            self._write_md(rel, f"# 演练记录 {i}\n\n{body}\n")
            vector_hits.append({"source_path": rel, "content": body})

        for idx in range(1, 4):
            self._write_md(
                f"03_知识/触发卡_{idx}.md",
                "---\n"
                "triggers: [蓝绿发布]\n"
                "---\n"
                f"# 触发经验卡 {idx}\n\n上线前务必冻结数据库结构变更（卡片 {idx}）。\n",
            )

        files = sorted(self.context.root.rglob("*.md"))
        # limit=4 -> trigger_quota = min(2, 4-1) = 2: rank #1 stays regular note, #2/#3 are 2 trigger cards, #4 is regular note
        res4 = passage_search.search(
            "蓝绿发布回滚演练记录",
            "formal",
            self.context,
            files,
            limit=4,
            vector_hits=vector_hits,
            requested_mode="hybrid",
        )
        paths4 = [r["source_path"] for r in res4["results"]]
        self.assertEqual(4, len(paths4))
        self.assertTrue(paths4[0].startswith("02_项目/蓝绿演示/笔记_"))
        self.assertTrue(paths4[1].startswith("03_知识/触发卡_"))
        self.assertTrue(paths4[2].startswith("03_知识/触发卡_"))
        self.assertNotEqual(paths4[1], paths4[2])
        self.assertTrue(paths4[3].startswith("02_项目/蓝绿演示/笔记_"))

        # limit=2 -> trigger_quota = min(2, 2-1) = 1: rank #1 regular, rank #2 trigger card
        res2 = passage_search.search(
            "蓝绿发布回滚演练记录",
            "formal",
            self.context,
            files,
            limit=2,
            vector_hits=vector_hits,
            requested_mode="hybrid",
        )
        paths2 = [r["source_path"] for r in res2["results"]]
        self.assertTrue(paths2[0].startswith("02_项目/蓝绿演示/笔记_"))
        self.assertTrue(paths2[1].startswith("03_知识/触发卡_"))

        # limit=1 -> trigger_quota = 0: never displaces rank #1
        res1 = passage_search.search(
            "蓝绿发布回滚演练记录",
            "formal",
            self.context,
            files,
            limit=1,
            vector_hits=vector_hits,
            requested_mode="hybrid",
        )
        self.assertTrue(res1["results"][0]["source_path"].startswith("02_项目/蓝绿演示/笔记_"))

        # not_when excluded card must NOT take a guaranteed slot and keeps 0.25x score
        self._write_md(
            "03_知识/排除触发卡.md",
            "---\n"
            "triggers: [蓝绿发布]\n"
            "not_when: [离线模式]\n"
            "---\n"
            "# 在线专用卡\n\n仅在线联调时执行的蓝绿发布检查。\n",
        )
        only_excluded_files = [
            *(self.context.root / f"02_项目/蓝绿演示/笔记_{i:02d}.md" for i in range(4)),
            self.context.root / "03_知识/排除触发卡.md",
        ]
        res_excl = passage_search.search(
            "离线模式 蓝绿发布",
            "formal",
            self.context,
            only_excluded_files,
            limit=5,
            vector_hits=vector_hits[:4] + [{"source_path": "03_知识/排除触发卡.md", "content": "仅在线联调时执行的蓝绿发布检查。"}],
            requested_mode="hybrid",
        )
        excl_paths = [r["source_path"] for r in res_excl["results"]]
        self.assertEqual("03_知识/排除触发卡.md", excl_paths[-1])
        self.assertTrue(res_excl["results"][-1]["condition_match"]["excluded_by_not_when"])
        self.assertLess(res_excl["results"][-1]["score"], res_excl["results"][0]["score"])

        # Temporal weighting under hybrid RRF: current_authoritative vs historical_explicit
        cur_rel = "02_项目/时序演示/现行方案.md"
        old_rel = "02_项目/时序演示/历史方案.md"
        cur_body = "星云总线采用双通道流式同步协议。"
        old_body = "星云总线采用单通道轮询同步协议。"
        self._write_md(cur_rel, "---\ndocument_role: current_snapshot\n---\n# 现行\n\n" + cur_body + "\n")
        self._write_md(old_rel, "---\ndocument_role: historical_record\n---\n# 历史\n\n" + old_body + "\n")
        temporal_files = [self.context.root / old_rel, self.context.root / cur_rel]
        temporal_hits = [
            {"source_path": old_rel, "content": old_body},
            {"source_path": cur_rel, "content": cur_body},
        ]
        normal_res = passage_search.search(
            "星云总线同步协议",
            "formal",
            self.context,
            temporal_files,
            limit=2,
            vector_hits=temporal_hits,
            requested_mode="hybrid",
        )
        self.assertEqual([cur_rel, old_rel], [r["source_path"] for r in normal_res["results"]])
        self.assertGreater(normal_res["results"][0]["score"], normal_res["results"][1]["score"])

        hist_res = passage_search.search(
            "以前的星云总线同步协议",
            "formal",
            self.context,
            temporal_files,
            limit=2,
            vector_hits=temporal_hits,
            requested_mode="hybrid",
        )
        self.assertEqual([old_rel, cur_rel], [r["source_path"] for r in hist_res["results"]])
        self.assertGreater(hist_res["results"][0]["score"], hist_res["results"][1]["score"])

    def test_parse_frontmatter_supports_yaml_block_scalars(self):
        md = (
            "---\n"
            "title: \"502, Gateway\"\n"
            "literal_clip: | # inline comment\n"
            "  第一行\n"
            "  # 块内井号保留为正文\n"
            "  第三行\n"
            "literal_strip: |-\n"
            "  行A\n"
            "  行B\n"
            "literal_keep: |+\n"
            "  保留尾部空行\n"
            "\n"
            "folded_strip: >-\n"
            "  第一句\n"
            "  第二句\n"
            "\n"
            "  第二段第一句\n"
            "  第二段第二句\n"
            "    缩进代码行\n"
            "  尾句\n"
            "explicit_indent: |2-\n"
            "    保留两格缩进\n"
            "  普通行\n"
            "triggers:\n"
            "  - port:8080\n"
            "  - >-\n"
            "    网关超时\n"
            "    排障\n"
            "custom_notes:\n"
            "  - |-\n"
            "    第一行备注\n"
            "    第二行备注\n"
            "  - >-\n"
            "    折叠首句\n"
            "    折叠尾句\n"
            "applies_when: >-\n"
            "  排查生产环境\n"
            "  反向代理错误\n"
            "---\n"
            "# 正文\n"
        )
        meta, body = ke.parse_frontmatter(md)
        self.assertEqual("# 正文\n", body)
        self.assertIsInstance(meta["title"], ke._QuotedStr)
        self.assertEqual("502, Gateway", str(meta["title"]))
        self.assertEqual("第一行\n# 块内井号保留为正文\n第三行\n", meta["literal_clip"])
        self.assertEqual("行A\n行B", meta["literal_strip"])
        self.assertEqual("保留尾部空行\n\n", meta["literal_keep"])
        self.assertEqual(
            "第一句 第二句\n第二段第一句 第二段第二句\n  缩进代码行\n尾句",
            meta["folded_strip"],
        )
        self.assertEqual("  保留两格缩进\n普通行", meta["explicit_indent"])
        self.assertEqual(["port:8080", "网关超时 排障"], meta["triggers"])
        self.assertEqual(["第一行备注\n第二行备注", "折叠首句 折叠尾句"], meta["custom_notes"])
        self.assertEqual("排查生产环境 反向代理错误", meta["applies_when"])


if __name__ == "__main__":
    unittest.main()
