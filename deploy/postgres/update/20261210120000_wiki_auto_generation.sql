-- 2026-12-10 — Wiki 首次生成改为「解析完成即自动开启」。
--
-- 背景：新建的 jonex_wiki 知识库默认 wiki_generation_requested = false，过去要知识库
-- 管理者在「内容编排」点「生成百科」才置 true。现在解析完成即自动开启
-- （capabilities/knowledge_base/services/jonex_wiki_service.ensure_first_generation），
-- 但**已经卡在「待编译」的存量库不会再走到编译步**（那条任务早已 completed），
-- 所以这里一次性补齐；否则部署后它们仍要人工点一次「重新编译」。
--
-- 幂等：只动仍为 false、且已经有解析完成（ready）文档的 jonex_wiki 库。
-- 空库不动 —— 它们的「生成百科」入口留着，首批上传时由编译步自动开启。

BEGIN;

UPDATE knowledge_base.knowledge_info ki
   SET wiki_generation_requested = TRUE
 WHERE ki.kb_type = 'jonex_wiki'
   AND ki.is_deleted = 0
   AND ki.wiki_generation_requested IS FALSE
   AND EXISTS (
       SELECT 1
         FROM knowledge_base.knowledge_documents d
        WHERE d.knowledge_base_id = ki.id
          AND d.tenant_id = ki.tenant_id
          AND d.is_deleted = 0
          AND d.status = 'ready'
   );

COMMIT;
