"""外部错题诊断推荐引擎 rec_v4 单元测试：Stage 4 LLM 边重审、同批互斥、权威 L3 标签隔离、反退化与子算子覆盖度剪枝。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from shuati.config import Settings, load_settings
from shuati.core import effective
from shuati.core.text_norm import compute_plain_fingerprint, normalize_text
from shuati.core.topology import generate_candidate_edges, load_question_features
from shuati.db.connection import get_connection
from shuati.db.schema import init_db
from shuati.llm.mocks import MOCK_RESPONSES
from shuati.services.diagnose_batch import diagnose_external_file_async
from shuati.services.mistake import (
    RECOMMENDATION_ENGINE_VERSION,
    diagnose_external_mistake_async,
)
from shuati.vectors.store import VectorStore

GS = "小学奥数"
SCOPE = "primary_olympiad"


def _setup_v4_env(tmp_path: Path) -> tuple[Path, Path, Path, Path, Settings]:
    db_path = tmp_path / "data" / "shuati.db"
    cfg_dir = tmp_path / "config"
    vec_dir = tmp_path / "data" / "vectors"
    drafts_dir = tmp_path / "data" / "drafts"
    cfg_dir.mkdir(parents=True, exist_ok=True)

    repo_cfg = Path("config")
    for fname in ("settings.yaml", "method_blacklist.yaml"):
        src = repo_cfg / fname
        txt = src.read_text(encoding="utf-8")
        if fname == "settings.yaml":
            txt = txt.replace("use_mock_llm: false", "use_mock_llm: true")
        (cfg_dir / fname).write_text(txt, encoding="utf-8")

    prompts_dst = cfg_dir / "prompts"
    prompts_dst.mkdir(parents=True, exist_ok=True)
    for pf in (repo_cfg / "prompts").glob("*.yaml"):
        (prompts_dst / pf.name).write_text(pf.read_text(encoding="utf-8"), encoding="utf-8")
    for sub_dir in ("subjects", "snippets"):
        if (repo_cfg / "prompts" / sub_dir).exists():
            dst_sub = prompts_dst / sub_dir
            dst_sub.mkdir(parents=True, exist_ok=True)
            for sf in (repo_cfg / "prompts" / sub_dir).glob("*"):
                if sf.is_file():
                    (dst_sub / sf.name).write_text(sf.read_text(encoding="utf-8"), encoding="utf-8")

    conn = get_connection(db_path)
    init_db(conn, config_dir=cfg_dir)
    conn.execute(
        "UPDATE grade_subjects SET taxonomy_status = 'LOCKED', taxonomy_version = '1.0' WHERE grade_subject = ?;",
        (GS,),
    )
    nodes = [
        ("n_l2_water", "L2", "行程问题", "流水行船与扶梯", ""),
        ("n_l2_train", "L2", "行程问题", "火车过桥与错车", ""),
        ("n_l2_meet", "L2", "行程问题", "相遇与追及问题", ""),
        ("n_l2_ratio", "L2", "行程问题", "比例与变速行程", ""),
        ("n_l2_pct", "L2", "典型应用题", "分数与百分数应用题", ""),
        ("n_l3_esc", "L3", "行程问题", "流水行船与扶梯", "扶梯总级数不变量转化"),
        ("n_l3_turn", "L3", "行程问题", "流水行船与扶梯", "航行折返区间与边界判定"),
        ("n_l3_cancel", "L3", "行程问题", "流水行船与扶梯", "相向流水水速抵消判定"),
        ("n_l3_river_sum", "L3", "行程问题", "流水行船与扶梯", "流水行船顺逆速和差转化"),
        ("n_l3_river_seg", "L3", "行程问题", "流水行船与扶梯", "分段顺逆航行时间求值"),
        ("n_l3_bridge", "L3", "行程问题", "火车过桥与错车", "火车过桥车身长度补偿"),
        ("n_l3_overtake", "L3", "行程问题", "火车过桥与错车", "同向超车车长与速度差"),
        ("n_l3_train_elim", "L3", "行程问题", "火车过桥与错车", "火车遇追消元求速度"),
        ("n_l3_chase_pt", "L3", "行程问题", "相遇与追及问题", "同向追及路程差公式转化"),
        ("n_l3_dual_cls", "L3", "行程问题", "相遇与追及问题", "相遇追及前后分类讨论"),
        ("n_l3_unit1", "L3", "行程问题", "相遇与追及问题", "工程设单位一合作类比求解"),
        ("n_l3_inv_ratio", "L3", "行程问题", "比例与变速行程", "速度比与时间反比转换"),
        ("n_l3_pct_inv", "L3", "典型应用题", "分数与百分数应用题", "等积反比转化求分率"),
    ]
    for nid, lvl, l1, l2, l3 in nodes:
        conn.execute(
            """
            INSERT INTO knowledge_nodes(
                node_id, grade_subject, taxonomy_version, node_level, l1_module, l2_entity, l3_operator
            ) VALUES (?, ?, '1.0', ?, ?, ?, ?);
            """,
            (nid, GS, lvl, l1, l2, l3),
        )
    conn.commit()
    conn.close()

    settings = load_settings(cfg_dir / "settings.yaml", env_path=tmp_path / ".env")
    settings.pipeline.use_mock_llm = True
    return db_path, cfg_dir, vec_dir, drafts_dir, settings


def _seed_q(
    conn: Any,
    uid: str,
    source_id: str,
    text: str,
    *,
    l1: str = "行程问题",
    step_specs: list[tuple[str, str, str | None]],
    scores: tuple[int, int, int, int] = (2, 1, 2, 1),
    answer: str = "42",
    traps: list[str] | None = None,
    motifs: list[str] | None = None,
    multiset_ans: list[str] | None = None,
) -> None:
    norm_t = normalize_text(text).normalized_text
    fp = compute_plain_fingerprint(norm_t, 0)
    if multiset_ans:
        fa = [
            {
                "label": "主问",
                "answer_type": "NUMERIC",
                "verify_mode": "SYMBOLIC",
                "collection_mode": "UNORDERED_MULTISET",
                "answer": "或".join(multiset_ans),
                "items": [{"expr": x} for x in multiset_ans],
            }
        ]
    else:
        fa = [
            {
                "label": "主问",
                "answer_type": "NUMERIC",
                "verify_mode": "SYMBOLIC",
                "collection_mode": "SINGLE",
                "answer": answer,
                "sympy_expr": answer,
            }
        ]
    c, s, t, l_sc = scores
    conn.execute(
        """
        INSERT INTO raw_questions(
            question_uid, grade_subject, source_type, source_collection, source_id,
            raw_question, content_hash, plain_fingerprint
        ) VALUES (?, ?, 'BATCH_JSONL', 'ch17', ?, ?, ?, ?);
        """,
        (uid, GS, source_id, norm_t, f"h_{uid}", fp),
    )
    conn.execute(
        """
        INSERT INTO questions(
            question_uid, grade_subject, m_question_text, m_format, m_verification_status,
            m_abstract_skeleton, m_primary_l1_module,
            m_c_score, m_s_score, m_t_score, m_l_score, m_final_answers_json
        ) VALUES (?, ?, ?, '解答题', 'VERIFIED_CONSENSUS', '行程骨架', ?, ?, ?, ?, ?, ?);
        """,
        (uid, GS, norm_t, l1, c, s, t, l_sc, json.dumps(fa, ensure_ascii=False)),
    )
    conn.execute(
        """
        INSERT INTO question_solutions(
            solution_id, question_uid, branch_id, is_optimal, source_origin, solution_markdown
        ) VALUES (?, ?, 'branch_1', 1, 'PRIMARY_VLM', '标准解析');
        """,
        (f"{uid}::b1", uid),
    )
    for idx, (sl1, sl2, snid) in enumerate(step_specs, start=1):
        conn.execute(
            """
            INSERT INTO question_steps(
                step_id, question_uid, branch_id, step_index, sub_goal, m_l1, m_l2, m_knowledge_node_id
            ) VALUES (?, ?, 'branch_1', ?, '子目标', ?, ?, ?);
            """,
            (f"{uid}::b1::{idx}", uid, idx, sl1, sl2, snid),
        )
    for tr in traps or []:
        conn.execute(
            "INSERT OR IGNORE INTO concepts(concept_id, kind, name, is_seed) VALUES (?, 'TRAP', ?, 1);",
            (f"TRAP:{tr}", tr),
        )
        conn.execute(
            "INSERT OR IGNORE INTO question_concepts(question_uid, concept_id, kind, origin) VALUES (?, ?, 'TRAP', 'MACHINE');",
            (uid, f"TRAP:{tr}"),
        )
    for mf in motifs or []:
        conn.execute(
            "INSERT OR IGNORE INTO concepts(concept_id, kind, name, is_seed) VALUES (?, 'MOTIF', ?, 0);",
            (f"MOTIF:{mf}", mf),
        )
        conn.execute(
            "INSERT OR IGNORE INTO question_concepts(question_uid, concept_id, kind, origin) VALUES (?, ?, 'MOTIF', 'MACHINE');",
            (uid, f"MOTIF:{mf}"),
        )
    for stg in ("S1", "S2", "S3C", "S3D", "S4"):
        conn.execute("INSERT INTO compile_state(question_uid, stage, status) VALUES (?, ?, 'OK');", (uid, stg))
    effective.recompute(conn, uid)


def _simple_diag(
    answer: str = "43",
    l2: str = "流水行船与扶梯",
    raw_l3: str = "扶梯总级数不变量转化",
    scores: tuple[int, int, int, int] = (2, 1, 2, 1),
    traps: list[str] | None = None,
) -> dict[str, Any]:
    c, s, t, l_sc = scores
    return {
        "visual_facts": "",
        "visual_ambiguity_flag": False,
        "visual_ambiguity_note": "",
        "method_summary": "列式消元",
        "solution_markdown": "详细步骤推导。",
        "final_answers": [
            {
                "label": "主问",
                "answer_type": "NUMERIC",
                "verify_mode": "SYMBOLIC",
                "collection_mode": "SINGLE",
                "answer": answer,
                "sympy_expr": answer,
            }
        ],
        "sympy_code": f"def verify():\n    return {{'主问': '{answer}'}}",
        "steps": [
            {
                "step_index": 1,
                "sub_goal": "核心列式",
                "core_formula": "a + b = c",
                "hint": "思考不变量",
                "raw_l1": "行程问题",
                "raw_l2": l2,
                "raw_l3": raw_l3,
            }
        ],
        "abstract_skeleton": "行程抽象骨架",
        "primary_l1_module": "行程问题",
        "matched_l2": [l2],
        "thinking_methods": ["消元转化"],
        "classic_motifs": [],
        "trap_tags": traps or [],
        "difficulty": {
            "C_concept_count": {"evidence": "概念证据", "score": c},
            "S_chain_length": {"evidence": "链长证据", "score": s},
            "T_trickiness": {"evidence": "技巧证据", "score": t},
            "L_computation_load": {"evidence": "计算证据", "score": l_sc},
        },
    }


def test_offline_topology_blocks_escalator_train_pointmass_and_pct_micro_isomorphism(tmp_path: Path) -> None:
    db_path, _, vec_dir, _, settings = _setup_v4_env(tmp_path)
    conn = get_connection(db_path)
    try:
        _seed_q(
            conn,
            "u_esc_same",
            "ch17_064",
            "丁丁搭乘自动扶梯下楼，向下走17阶需32秒，向下走34阶需21秒，不走需几秒？",
            step_specs=[("行程问题", "流水行船与扶梯", "n_l3_esc")],
            scores=(2, 1, 2, 1),
            motifs=["扶梯问题"],
        )
        _seed_q(
            conn,
            "u_esc_flip",
            "ch18_003",
            "某人匀速上下一自动扶梯，上电梯时上了150步，下电梯时下了50步，扶梯共多少级？",
            step_specs=[("行程问题", "流水行船与扶梯", "n_l3_esc")],
            scores=(2, 1, 2, 1),
            motifs=["扶梯问题"],
        )
        _seed_q(
            conn,
            "u_train",
            "ch17_075",
            "一列火车通过430米大桥用30秒，速度提高一倍通过2180米隧道用50秒，求车长。",
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_bridge")],
            scores=(2, 1, 1, 2),
            traps=["TRAP_EXTENDED_BODY_LENGTH"],
            motifs=["火车过桥"],
        )
        _seed_q(
            conn,
            "u_overtake",
            "ch17_076",
            "长3米速度30米/秒的汽车超越长17米速度26米/秒的卡车，需几秒？",
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_overtake")],
            scores=(1, 1, 2, 1),
            traps=["TRAP_EXTENDED_BODY_LENGTH"],
        )
        _seed_q(
            conn,
            "u_pt_chase",
            "ch17_013",
            "甲乙从相距600米的两地同向行进，甲每分70米，乙每分50米，几分钟追上？",
            step_specs=[("行程问题", "相遇与追及问题", "n_l3_chase_pt")],
            scores=(1, 1, 1, 1),
        )
        _seed_q(
            conn,
            "u_truck",
            "ch17_069",
            "货车满载每小时30千米，空车速度是3倍，20小时往返5次，求两地距离。",
            step_specs=[("行程问题", "比例与变速行程", "n_l3_inv_ratio")],
            scores=(2, 1, 1, 1),
        )
        _seed_q(
            conn,
            "u_pct_micro",
            "ch20_030",
            "某人上班时，车速降低了50%，那么路上时间增加了____%。",
            step_specs=[
                ("典型应用题", "分数与百分数应用题", "n_l3_pct_inv"),
                ("行程问题", "比例与变速行程", "n_l3_inv_ratio"),
            ],
            scores=(1, 1, 2, 1),
        )
        conn.commit()

        uids = ["u_esc_same", "u_esc_flip", "u_train", "u_overtake", "u_pt_chase", "u_truck", "u_pct_micro"]
        mat = np.tile(np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32), (len(uids), 1))
        store = VectorStore(vec_dir)
        store._save_npz(store.npz_path("surface", SCOPE), uids, ["h"] * len(uids), mat)
        store._save_npz(store.npz_path("skeleton", SCOPE), uids, ["h"] * len(uids), mat)
        store._save_meta(
            {
                "embedding_model": "mock",
                "dimension": 4,
                "meta_version": 1,
                "quantiles": {
                    f"{SCOPE}::surface": [i / 100.0 for i in range(101)],
                    f"{SCOPE}::skeleton": [i / 100.0 for i in range(101)],
                },
            }
        )

        feats = load_question_features(conn, grade_subject=GS)
        cands = generate_candidate_edges(
            conn, store, grade_subject=GS, scope_slug=SCOPE, topology_cfg=settings.topology, features=feats
        )
        iso_pairs = {(e.source_uid, e.target_uid) for e in cands if e.relation_type == "ISOMORPHIC"}
        ct_pairs = {(e.source_uid, e.target_uid) for e in cands if e.relation_type == "CONTRASTIVE"}

        assert ("u_esc_same", "u_train") not in iso_pairs
        assert ("u_overtake", "u_pt_chase") not in iso_pairs
        assert ("u_pct_micro", "u_truck") not in iso_pairs
        assert ("u_esc_flip", "u_esc_same") not in iso_pairs
        assert ("u_esc_flip", "u_esc_same") in ct_pairs
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_s4_llm_verified_re_audited_escalator_reslotted_and_authoritative_l3_label(
    tmp_path: Path,
) -> None:
    db_path, cfg_dir, vec_dir, drafts_dir, settings = _setup_v4_env(tmp_path)
    conn = get_connection(db_path)
    try:
        esc_q = "丁丁搭乘一座自动扶梯下楼。向下走17阶需要32秒；向下走34阶需要21秒。不走需几秒？"
        _seed_q(
            conn,
            "u_esc_orig",
            "ch17_064",
            esc_q,
            step_specs=[("行程问题", "流水行船与扶梯", "n_l3_esc")],
            scores=(2, 1, 2, 1),
            answer="43",
            motifs=["扶梯问题"],
        )
        _seed_q(
            conn,
            "u_esc_bidir",
            "ch18_003",
            "某人匀速上下一自动扶梯，上电梯时上了150步，下电梯时下了50步，问自动扶梯共多少级？",
            step_specs=[("行程问题", "流水行船与扶梯", "n_l3_esc")],
            scores=(2, 1, 2, 1),
            answer="75",
            motifs=["扶梯问题"],
        )
        _seed_q(
            conn,
            "u_train_bad",
            "ch17_075",
            "一列火车通过430米大桥用30秒，提速一倍过2180米隧道用50秒，求火车长。",
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_bridge")],
            scores=(2, 1, 1, 2),
            answer="320",
            traps=["TRAP_EXTENDED_BODY_LENGTH"],
        )
        # 模拟历史遗留误判：Stage 4 曾把 u_esc_orig <-> u_train_bad 标为 LLM_VERIFIED ISOMORPHIC，把 u_esc_bidir 标为 RULE_MATRIX ISOMORPHIC
        conn.execute(
            """
            INSERT INTO question_relations(
                source_question_uid, target_question_uid, relation_type,
                is_directed, is_cross_scope, surface_sim, skeleton_sim, surface_pct, skeleton_pct,
                containment_score, trap_overlap, confidence_source, pedagogical_note, rule_version
            ) VALUES
            ('u_esc_orig', 'u_train_bad', 'ISOMORPHIC', 0, 0, 0.79, 0.86, 0.8, 0.88, 0.5, 0.0, 'LLM_VERIFIED', '历史误判消元同构', '2.4-init'),
            ('u_esc_bidir', 'u_esc_orig', 'ISOMORPHIC', 0, 0, 0.84, 0.94, 0.85, 0.95, 1.0, 0.0, 'RULE_MATRIX', '', '2.4-init');
            """
        )

        # 同时测试权威 L3 隔离：ch17_078 真实挂载 n_l3_turn (df=3)，而 n_l3_cancel (df=2) 仅挂在另外 2 题上
        boat_q = "A、B相距10千米，游船往返共用3小时，第1小时比第3小时多行8千米，求水速。"
        _seed_q(
            conn,
            "u_boat_orig",
            "ch17_078",
            boat_q,
            step_specs=[
                ("行程问题", "流水行船与扶梯", "n_l3_turn"),
                ("行程问题", "流水行船与扶梯", "n_l3_river_sum"),
            ],
            scores=(3, 2, 3, 2),
            answer="8",
        )
        for k in (1, 2):
            _seed_q(
                conn,
                f"u_turn_peer_{k}",
                f"ch17_turn_{k}",
                f"单船往返折返分段测试题 {k}",
                step_specs=[("行程问题", "流水行船与扶梯", "n_l3_turn")],
                scores=(3, 2, 3, 1),
            )
            _seed_q(
                conn,
                f"u_cancel_{k}",
                f"ch17_cancel_{k}",
                f"双船相向水速抵消测试题 {k}",
                step_specs=[("行程问题", "流水行船与扶梯", "n_l3_cancel")],
                scores=(3, 2, 2, 1),
            )
        # 3 道同质顺逆水铺垫题，验证第 3 题零新算子被子模覆盖度剪除
        _seed_q(
            conn,
            "u_sc_1",
            "ch17_047",
            "轮船顺流6小时、逆流8小时，水速3千米/时，求两码头距离。",
            step_specs=[
                ("行程问题", "流水行船与扶梯", "n_l3_river_sum"),
                ("行程问题", "比例与变速行程", "n_l3_inv_ratio"),
            ],
            scores=(2, 1, 2, 1),
        )
        _seed_q(
            conn,
            "u_sc_2",
            "ch17_046",
            "轮船往返需32小时，逆水比顺水多8小时，求另一快艇往返时间。",
            step_specs=[
                ("行程问题", "流水行船与扶梯", "n_l3_river_seg"),
                ("行程问题", "流水行船与扶梯", "n_l3_river_sum"),
            ],
            scores=(2, 2, 1, 2),
        )
        _seed_q(
            conn,
            "u_sc_3_dup",
            "ch06_002",
            "甲船逆水18小时顺水10小时，乙船逆水15小时，求乙船顺水几小时。",
            step_specs=[
                ("行程问题", "流水行船与扶梯", "n_l3_river_seg"),
                ("行程问题", "流水行船与扶梯", "n_l3_river_sum"),
            ],
            scores=(2, 2, 1, 1),
        )
        conn.commit()

        res_esc = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=esc_q,
            grade_subject=GS,
            diagnosis_json=_simple_diag(answer="43"),
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        assert res_esc["recommendation_engine_version"] == RECOMMENDATION_ENGINE_VERSION
        # 火车题 ch17_075 绝不出现在同构变式栏；ch18_003 自动归位至辨析/排雷栏
        assert res_esc["recommendations"]["isomorphic_variants"] == []
        ct_uids = [x["question_uid"] for x in res_esc["recommendations"]["contrastive_and_traps"]]
        assert ct_uids == ["u_esc_bidir"]

        # 故意在单路草稿 raw_l3 填入“相向流水水速抵消判定”(df=2)，验证仍严格采用原题权威节点“航行折返区间与边界判定”(df=3)
        res_boat = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=boat_q,
            grade_subject=GS,
            diagnosis_json=_simple_diag(
                answer="8",
                l2="流水行船与扶梯",
                raw_l3="相向流水水速抵消判定",
                scores=(3, 2, 3, 2),
            ),
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        assert res_boat["submodel_inventory"]["submodel_label"] == "流水行船与扶梯 · 航行折返区间与边界判定"
        assert res_boat["submodel_inventory"]["total_in_db"] == 3
        sc_boat = [x["question_uid"] for x in res_boat["recommendations"]["scaffold_foundations"]]
        assert "u_sc_3_dup" not in sc_boat
        assert len(sc_boat) == 2
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_batch_mutual_exclusion_and_dual_branch_scaffold_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, cfg_dir, vec_dir, drafts_dir, settings = _setup_v4_env(tmp_path)
    conn = get_connection(db_path)
    try:
        q_boss = "甲乙骑车从桥头桥尾同时相向出发，火车60秒车尾超甲且车头遇乙，又60秒车尾离桥且甲乙相遇，求桥长倍数。"
        q_peer_in_batch = "火车通过430米大桥用30秒，提速一倍通过2180米隧道用50秒，求车长。"
        _seed_q(
            conn,
            "u_boss_train",
            "ch17_077",
            q_boss,
            step_specs=[
                ("行程问题", "火车过桥与错车", "n_l3_bridge"),
                ("行程问题", "火车过桥与错车", "n_l3_train_elim"),
                ("行程问题", "相遇与追及问题", "n_l3_chase_pt"),
            ],
            scores=(3, 2, 2, 2),
            answer="2",
            traps=["TRAP_EXTENDED_BODY_LENGTH"],
        )
        _seed_q(
            conn,
            "u_peer_train",
            "ch17_075",
            q_peer_in_batch,
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_bridge")],
            scores=(2, 1, 2, 1),
            answer="320",
            traps=["TRAP_EXTENDED_BODY_LENGTH"],
        )
        _seed_q(
            conn,
            "u_good_scaf",
            "ch17_040",
            "火车从身后通过同向行人用20秒、通过骑车人用22秒，求火车长。",
            step_specs=[
                ("行程问题", "火车过桥与错车", "n_l3_bridge"),
                ("行程问题", "火车过桥与错车", "n_l3_train_elim"),
            ],
            scores=(2, 2, 2, 1),
            answer="880",
        )
        # 通用相遇/追及前后双解题：对无多解确定态的 u_boss_train 必须被确定性守卫拦截
        _seed_q(
            conn,
            "u_dual_noise",
            "ch17_014",
            "甲乙从相距600米两地同向出发，甲70乙50，多少分钟后两人相距100米？",
            step_specs=[
                ("行程问题", "相遇与追及问题", "n_l3_dual_cls"),
                ("行程问题", "相遇与追及问题", "n_l3_chase_pt"),
            ],
            scores=(1, 2, 2, 1),
            multiset_ans=["25", "35"],
        )
        conn.commit()

        monkeypatch.setitem(
            MOCK_RESPONSES,
            "DIAGNOSE:vlm_primary",
            _simple_diag(answer="2", l2="火车过桥与错车", raw_l3="火车遇追消元求速度", scores=(3, 2, 2, 2)),
        )

        # 1. 单题独立诊断 q_boss 时：允许推荐 u_peer_train 与 u_good_scaf，但严禁混入双解题 u_dual_noise
        single_res = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=q_boss,
            grade_subject=GS,
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        single_sc = [x["question_uid"] for x in single_res["recommendations"]["scaffold_foundations"]]
        assert "u_dual_noise" not in single_sc
        assert "u_peer_train" in single_sc
        assert "u_good_scaf" in single_sc

        # 2. 批量诊断同时包含 q_boss 与 q_peer_in_batch（复用已有草稿）：自动检测同批互斥集合变化并剔除 u_peer_train
        md_batch = tmp_path / "batch_two.md"
        md_batch.write_text(
            f"## 题1\n{q_boss}\n\n---\n\n## 题2\n{q_peer_in_batch}\n",
            encoding="utf-8",
        )
        batch_res = await diagnose_external_file_async(
            conn,
            settings,
            file_path=md_batch,
            grade_subject=GS,
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
            force=False,
        )
        assert batch_res["total"] == 2
        item1_sc = [
            x["question_uid"]
            for x in batch_res["items"][0]["result"]["recommendations"]["scaffold_foundations"]
        ]
        assert "u_peer_train" not in item1_sc
        assert "u_dual_noise" not in item1_sc
        assert item1_sc == ["u_good_scaf"]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_rec_v42_basic_3q_filter_static_bridge_river_guard_and_sister_dedup(
    tmp_path: Path,
) -> None:
    """验证 rec_v4.2 四项审计修复：单步基本三量过滤、静态过桥三栏护栏、陆地往返防流水伪同构、排雷姊妹题去重及新细粒度陷阱枚举。"""
    db_path, cfg_dir, vec_dir, drafts_dir, settings = _setup_v4_env(tmp_path)
    conn = get_connection(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO knowledge_nodes(
                node_id, grade_subject, taxonomy_version, node_level, l1_module, l2_entity, l3_operator
            ) VALUES (?, ?, '1.0', 'L3', ?, ?, ?);
            """,
            [
                ("n_l3_basic_3q", GS, "行程问题", "相遇与追及问题", "行程基本三量与单位换算"),
                ("n_l3_ratio_tot", GS, "行程问题", "比例与变速行程", "比例份数与量率对应求全程"),
                ("n_l3_meet_cross", GS, "行程问题", "火车过桥与错车", "相向错车车长和与速度和"),
                ("n_l3_async", GS, "行程问题", "多次相遇与往返行程", "错时出发与参照物时间转化"),
                ("n_l3_3s", GS, "行程问题", "多次相遇与往返行程", "两岸往返全程倍数转化"),
            ],
        )

        # (A) Q6 场景：货车双速往返 (1290) -> 过滤单步基本三量 ch17_002，保留 ch17_016；拦截流水行船 ch17_047 伪同构
        q_truck = "一辆货车从甲地往乙地运货后空车返回，满载每小时30千米，空车速度是3倍，20小时往返5次，求两地距离。"
        _seed_q(
            conn,
            "u_q6_truck",
            "ch17_069",
            q_truck,
            step_specs=[
                ("行程问题", "相遇与追及问题", "n_l3_basic_3q"),
                ("行程问题", "比例与变速行程", "n_l3_inv_ratio"),
            ],
            scores=(2, 1, 1, 1),
            answer="90",
            traps=["TRAP_AVERAGE_HARMONIC"],
        )
        _seed_q(
            conn,
            "u_sc_good_ratio",
            "ch17_016",
            "小明120米/分跑步上学，改300米/分骑车少用6分钟，求家校距离。",
            step_specs=[
                ("行程问题", "比例与变速行程", "n_l3_ratio_tot"),
                ("行程问题", "比例与变速行程", "n_l3_inv_ratio"),
            ],
            scores=(1, 1, 1, 1),
            answer="1200",
        )
        _seed_q(
            conn,
            "u_sc_trivial",
            "ch17_002",
            "汽车以每小时110千米从A开往B，相距660千米，走完全程需几小时？",
            step_specs=[("行程问题", "相遇与追及问题", "n_l3_basic_3q")],
            scores=(1, 1, 1, 1),
            answer="6",
        )
        _seed_q(
            conn,
            "u_iso_river_bad",
            "ch17_047",
            "轮船往返于A、B两码头，顺流用6小时，逆流用8小时，水流速度3千米/时，求两码头距离。",
            step_specs=[
                ("行程问题", "流水行船与扶梯", "n_l3_river_sum"),
                ("行程问题", "比例与变速行程", "n_l3_inv_ratio"),
            ],
            scores=(2, 1, 2, 1),
            answer="144",
            motifs=["流水行船"],
        )

        # (B) Q10 场景：单车静态桥隧变速 (1355) -> 保留过桥基础 ch17_038，拦截追行人 ch17_040 与双车窗前错车 ch17_042
        q_bridge = "一列火车通过430米的大桥用了30秒，通过2180米的隧道速度提高一倍用了50秒，求火车长。"
        _seed_q(
            conn,
            "u_q10_bridge",
            "ch17_075",
            q_bridge,
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_bridge")],
            scores=(2, 1, 1, 2),
            answer="320",
            traps=["TRAP_BRIDGE_ON_VS_PASS"],
            motifs=["火车过桥"],
        )
        _seed_q(
            conn,
            "u_bridge_scaf",
            "ch17_038",
            "一辆长350米的火车通过一座长550米的大桥用了15秒，求火车的速度。",
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_bridge")],
            scores=(1, 1, 1, 1),
            answer="60",
            motifs=["火车过桥"],
        )
        _seed_q(
            conn,
            "u_dyn_ped_bad",
            "ch17_040",
            "铁路旁平行小路有一行人与骑车人同向行进，火车从身后通过行人用20秒、通过骑车人用22秒，求火车长。",
            step_specs=[
                ("行程问题", "火车过桥与错车", "n_l3_overtake"),
                ("行程问题", "火车过桥与错车", "n_l3_bridge"),
                ("行程问题", "火车过桥与错车", "n_l3_train_elim"),
            ],
            scores=(2, 2, 2, 1),
            answer="880",
            motifs=["火车过桥"],
        )
        _seed_q(
            conn,
            "u_dual_win_bad",
            "ch17_042",
            "甲、乙两列火车相向而行，唐僧发现两车错车用23秒，甲车上的孙悟空看乙车经过窗前用9秒，求甲车长。",
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_meet_cross")],
            scores=(2, 1, 2, 1),
            answer="770",
            traps=["TRAP_EXTENDED_BODY_LENGTH", "TRAP_DIRECTION_REF_POINT"],
            motifs=["火车过桥"],
        )

        # (C) Q9 场景：错时同点二次相遇 (1915) -> 排雷栏遇到 ch17_031 与 ch17_032 近孪生姊妹题仅保留 1 题
        q_async = "甲与乙分别从相距420千米的A、B两地相向往返，乙速20、甲速15，前两次相遇点相同，甲提前几小时出发？"
        _seed_q(
            conn,
            "u_q9_async",
            "ch17_074",
            q_async,
            step_specs=[("行程问题", "多次相遇与往返行程", "n_l3_async")],
            scores=(3, 2, 2, 2),
            answer="7",
            traps=["TRAP_ASYNC_SYNC_CONFUSION", "TRAP_DIRECTION_REF_POINT"],
        )
        _seed_q(
            conn,
            "u_sis_a",
            "ch17_032",
            "甲、乙两人分别从A、B两地同时出发相向往返，第一次相遇点离A地800米，第二次相遇点离A地500米，求A、B距离。",
            step_specs=[("行程问题", "多次相遇与往返行程", "n_l3_3s")],
            scores=(3, 1, 2, 1),
            answer="1450",
            traps=["TRAP_DIRECTION_REF_POINT"],
        )
        _seed_q(
            conn,
            "u_sis_b",
            "ch17_031",
            "甲、乙两人分别从A、B两地同时出发相向往返，第一次相遇点离A地800米，第二次相遇点离B地500米，求A、B距离。",
            step_specs=[("行程问题", "多次相遇与往返行程", "n_l3_3s")],
            scores=(3, 1, 2, 1),
            answer="1900",
            traps=["TRAP_DIRECTION_REF_POINT"],
        )
        conn.execute(
            """
            INSERT INTO question_relations(
                source_question_uid, target_question_uid, relation_type,
                is_directed, is_cross_scope, surface_sim, skeleton_sim, surface_pct, skeleton_pct,
                containment_score, trap_overlap, confidence_source, pedagogical_note, rule_version
            ) VALUES
            ('u_q9_async', 'u_sis_a', 'CONTRASTIVE', 0, 0, 0.871, 0.904, 0.9, 0.9, 0.5, 0.5, 'LLM_VERIFIED', '同步3S对比错时', '2.4-init'),
            ('u_q9_async', 'u_sis_b', 'CONTRASTIVE', 0, 0, 0.862, 0.905, 0.9, 0.9, 0.5, 0.5, 'LLM_VERIFIED', '同步3S对比错时', '2.4-init');
            """
        )
        conn.commit()

        res_q6 = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=q_truck,
            grade_subject=GS,
            diagnosis_json=_simple_diag(
                answer="90",
                l2="比例与变速行程",
                raw_l3="速度比与时间反比转换",
                scores=(2, 1, 1, 1),
                traps=["TRAP_AVERAGE_HARMONIC"],
            ),
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        sc_q6 = [x["question_uid"] for x in res_q6["recommendations"]["scaffold_foundations"]]
        iso_q6 = [x["question_uid"] for x in res_q6["recommendations"]["isomorphic_variants"]]
        assert sc_q6 == ["u_sc_good_ratio"]
        assert "u_sc_trivial" not in sc_q6
        assert "u_iso_river_bad" not in iso_q6

        res_q10 = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=q_bridge,
            grade_subject=GS,
            diagnosis_json=_simple_diag(
                answer="320",
                l2="火车过桥与错车",
                raw_l3="火车过桥车身长度补偿",
                scores=(2, 1, 1, 2),
                traps=["TRAP_BRIDGE_ON_VS_PASS"],
            ),
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        sc_q10 = [x["question_uid"] for x in res_q10["recommendations"]["scaffold_foundations"]]
        iso_q10 = [x["question_uid"] for x in res_q10["recommendations"]["isomorphic_variants"]]
        ct_q10 = [x["question_uid"] for x in res_q10["recommendations"]["contrastive_and_traps"]]
        assert "u_bridge_scaf" in sc_q10
        assert "u_dyn_ped_bad" not in sc_q10
        assert "u_dual_win_bad" not in sc_q10
        assert "u_sc_trivial" not in sc_q10
        assert iso_q10 == []
        assert ct_q10 == []

        res_q9 = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=q_async,
            grade_subject=GS,
            diagnosis_json=_simple_diag(
                answer="7",
                l2="多次相遇与往返行程",
                raw_l3="错时出发与参照物时间转化",
                scores=(3, 2, 2, 2),
                traps=["TRAP_ASYNC_SYNC_CONFUSION", "TRAP_MIDPOINT_OFFSET_DOUBLE"],
            ),
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        ct_q9 = [x["question_uid"] for x in res_q9["recommendations"]["contrastive_and_traps"]]
        assert len(ct_q9) == 1
        assert ct_q9[0] in ("u_sis_a", "u_sis_b")
        # 同时验证已人工校准原题 u_q9_async 覆盖了单路草稿误注入的 TRAP_MIDPOINT_OFFSET_DOUBLE
        # (此处先为 u_q9_async 补写激活 trap_tags_json 覆写再测)
        from shuati.services.practice import apply_single_override

        apply_single_override(
            conn,
            "u_q9_async",
            field_name="trap_tags_json",
            value='["TRAP_ASYNC_SYNC_CONFUSION", "TRAP_DIRECTION_REF_POINT"]',
            reason="测试权威人工陷阱隔离",
            human_dir=tmp_path / "human",
        )
        res_q9_ov = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=q_async,
            grade_subject=GS,
            diagnosis_json=_simple_diag(
                answer="7",
                l2="多次相遇与往返行程",
                raw_l3="错时出发与参照物时间转化",
                scores=(3, 2, 2, 2),
                traps=["TRAP_MIDPOINT_OFFSET_DOUBLE"],
            ),
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        assert res_q9_ov["effective_trap_tags"] == ["TRAP_ASYNC_SYNC_CONFUSION", "TRAP_DIRECTION_REF_POINT"]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_rec_v43_boss_elo_guard_prereq_diversity_fact_grounding_and_inventory_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 rec_v4.3 四项改进：压轴排雷防倒挂、复合母题先修 L2 多样性席位、推荐理由事实锚定清洗、通用算子库存透明化。"""
    from shuati.models.schemas import DiagnoseRerankBatchOutput, DiagnoseRerankItem
    from shuati.services.mistake import _contrastive_elo_ok, _sanitize_rerank_reason

    # 1. 压轴题 (ref_elo >= 1800) 排雷 Elo 下界收紧，拦截 1405 Elo 常规题倒挂，放行 1795/2135 Elo 同阶题
    assert _contrastive_elo_ok(1405, 1915, same_l2=True, cand_c_score=2, has_shared_trap=True) is False
    assert _contrastive_elo_ok(1795, 1915, same_l2=True, cand_c_score=2, has_shared_trap=True) is True
    assert _contrastive_elo_ok(2135, 1915, same_l2=True, cand_c_score=3, has_shared_trap=True) is True
    # 中档题 (ref_elo=1680) 仍正常允许 1405 Elo 排雷题
    assert _contrastive_elo_ok(1405, 1680, same_l2=True, cand_c_score=2, has_shared_trap=True) is True

    # 2. 推荐理由题干字面事实锚定：双题均无“距B”却编造“距A与距B”时自动回退 Stage 4 已验真原注
    sanitized = _sanitize_rerank_reason(
        "通过二次相遇点距A与距B的参照差异，辨析折返位置列式方向。",
        mistake_text="甲乙从相距420千米的A、B两地相向往返，前两次相遇点相同，甲提前几小时？",
        cand_text="甲乙同时出发相向往返，第一次相遇点离A地800米，第二次相遇点离A地500米，求距离。",
        prior_verified_note="形似点：均两端往返两遇；分叉点：源题同时出发用三倍全程，目标题错时须截取对称段。",
        default_reason="易混条件对比辨析题",
    )
    assert "距B" not in sanitized
    assert "错时" in sanitized

    # 当候选题确实含“离B地500米”时保留合法理由
    kept = _sanitize_rerank_reason(
        "二次相遇参考点由离A地翻转为离B地，辨析折返距离列式分叉。",
        mistake_text="第一次在距A地32千米相遇，第二次在距A地64千米相遇。",
        cand_text="第一次相遇点离A地800米，第二次相遇点离B地500米。",
        prior_verified_note="",
        default_reason="默认理由",
    )
    assert "离B地" in kept

    # 3. 端到端验证：先修 L2 多样性席位保底 + 通用算子 compatible_isomorphic_peers 库存统计
    db_path, cfg_dir, vec_dir, drafts_dir, settings = _setup_v4_env(tmp_path)
    conn = get_connection(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO knowledge_nodes(
                node_id, grade_subject, taxonomy_version, node_level, l1_module, l2_entity, l3_operator
            ) VALUES (?, ?, '1.0', ?, ?, ?, ?);
            """,
            [
                ("n_l2_multi", GS, "L2", "行程问题", "多次相遇与往返行程", ""),
                ("n_l3_async_v43", GS, "L3", "行程问题", "多次相遇与往返行程", "错时出发与参照物时间转化"),
                ("n_l3_turn_2s", GS, "L3", "行程问题", "多次相遇与往返行程", "折返相遇双程补全转化"),
                ("n_l3_prereq_async", GS, "L3", "行程问题", "相遇与追及问题", "错时出发与同时到达转化"),
            ],
        )
        conn.execute(
            """
            INSERT INTO knowledge_edges(grade_subject, source_node_id, target_node_id, edge_type, weight)
            VALUES (?, 'n_l2_meet', 'n_l2_multi', 'PREREQUISITE', 1.0);
            """,
            (GS,),
        )
        q_boss = "甲与乙分别从相距420千米的A、B两地相向往返，乙速20甲速15，两次相遇点相同，甲提前几小时？"
        _seed_q(
            conn,
            "u_boss_q9",
            "ch17_074",
            q_boss,
            step_specs=[("行程问题", "多次相遇与往返行程", "n_l3_async_v43")],
            scores=(3, 2, 2, 2),
            answer="7",
            traps=["TRAP_ASYNC_SYNC_CONFUSION"],
        )
        # 5 道主 L2 候选（各具不同非数字表皮与不同算子，避免模板去重）占满前排，1 道先修 L2 错时折返遗珠排第 6
        distinct_words = ("轿车公路", "快艇河岸", "骑兵营地", "猎犬草地", "信使驿站")
        for i, w_tag in enumerate(distinct_words, start=1):
            conn.execute(
                "INSERT INTO knowledge_nodes(node_id, grade_subject, taxonomy_version, node_level, l1_module, l2_entity, l3_operator) VALUES (?, ?, '1.0', 'L3', '行程问题', '多次相遇与往返行程', ?);",
                (f"n_l3_turn_sub_{i}", GS, f"折返双程子算子{w_tag[:2]}"),
            )
            _seed_q(
                conn,
                f"u_same_l2_{i}",
                f"ch24_same_{i}",
                f"{w_tag}多次往返候选铺垫题，全程 {100 * i} 米。",
                step_specs=[("行程问题", "多次相遇与往返行程", f"n_l3_turn_sub_{i}")],
                scores=(2, 2, 1, 1),
                answer=str(10 * i),
            )
        _seed_q(
            conn,
            "u_prereq_gem",
            "ch17_060",
            "小张8点从甲地、小王9点从乙地错时相向出发，小张到乙地返回12点与小王同时到甲地，求首遇距甲地距离。",
            step_specs=[("行程问题", "相遇与追及问题", "n_l3_prereq_async")],
            scores=(2, 2, 2, 1),
            answer="96",
        )
        conn.commit()

        all_uids = ["u_boss_q9", *[f"u_same_l2_{i}" for i in range(1, 6)], "u_prereq_gem"]
        mat = np.tile(np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32), (len(all_uids), 1))
        store = VectorStore(vec_dir)
        store._save_npz(store.npz_path("surface", SCOPE), all_uids, ["h"] * len(all_uids), mat)
        store._save_npz(store.npz_path("skeleton", SCOPE), all_uids, ["h"] * len(all_uids), mat)

        captured_cands: list[dict[str, Any]] = []
        import shuati.services.mistake as m_mod

        orig_builder = m_mod.build_diagnose_rerank_messages

        def _spy_builder(*, grade_subject: str, mistake_summary: dict[str, Any], candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
            captured_cands.extend(candidates)
            return orig_builder(grade_subject=grade_subject, mistake_summary=mistake_summary, candidates=candidates)

        monkeypatch.setattr(m_mod, "build_diagnose_rerank_messages", _spy_builder)
        monkeypatch.setattr(
            m_mod,
            "EmbeddingClient",
            type(
                "_FixedEmb",
                (),
                {
                    "__init__": lambda self, *a, **kw: None,
                    "embed_texts": lambda self, texts, **kw: _async_return([[1.0, 0.0, 0.0, 0.0] for _ in texts]),
                    "aclose": lambda self: _async_return(None),
                },
            ),
        )
        monkeypatch.setitem(
            MOCK_RESPONSES,
            "DIAGNOSE_RERANK:judge_llm",
            DiagnoseRerankBatchOutput(
                decisions=[
                    DiagnoseRerankItem(candidate_id="c01", verdict="SCAFFOLD", pedagogical_reason="铺垫折返合走双程"),
                    DiagnoseRerankItem(candidate_id="c05", verdict="SCAFFOLD", pedagogical_reason="铺垫错时出发折返同步对齐"),
                ]
            ).model_dump(),
        )

        res = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=q_boss,
            grade_subject=GS,
            diagnosis_json=_simple_diag(
                answer="7",
                l2="多次相遇与往返行程",
                raw_l3="错时出发与参照物时间转化",
                scores=(3, 2, 2, 2),
                traps=["TRAP_ASYNC_SYNC_CONFUSION"],
            ),
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        sc_rerank_uids = [c["uid"] for c in captured_cands if c["proposed_slot"] == "SCAFFOLD"]
        assert "u_prereq_gem" in sc_rerank_uids
        sc_final_uids = [x["question_uid"] for x in res["recommendations"]["scaffold_foundations"]]
        assert "u_prereq_gem" in sc_final_uids
        assert "compatible_isomorphic_peers" in res["submodel_inventory"]

        # 5) 静态过桥“完全通过(B+L)” vs “整车完全在桥上(B-L)” 必须直通 CONTRASTIVE_TRAP 而非被 ISOMORPHIC 抢占
        q_bridge_pass = "一列火车通过一座长 430 米的大桥用了 30 秒，通过长 2180 米的隧道速度提高一倍用了 50 秒，求火车长。"
        _seed_q(
            conn,
            "u_br_orig",
            "ch17_075",
            q_bridge_pass,
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_bridge")],
            scores=(2, 1, 1, 2),
            answer="320",
            traps=["TRAP_BRIDGE_ON_VS_PASS"],
            motifs=["火车过桥"],
        )
        _seed_q(
            conn,
            "u_br_on_flip",
            "ext_aa026a8f65",
            "一列火车匀速通过长 1000 米的大桥共用 60 秒；整列火车完全在桥上的时间为 40 秒，求火车长。",
            step_specs=[("行程问题", "火车过桥与错车", "n_l3_bridge")],
            scores=(2, 1, 2, 1),
            answer="200",
            traps=["TRAP_BRIDGE_ON_VS_PASS"],
            motifs=["火车过桥"],
        )
        conn.commit()
        all_uids_2 = [*all_uids, "u_br_orig", "u_br_on_flip"]
        mat_2 = np.tile(np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32), (len(all_uids_2), 1))
        store._save_npz(store.npz_path("surface", SCOPE), all_uids_2, ["h"] * len(all_uids_2), mat_2)
        store._save_npz(store.npz_path("skeleton", SCOPE), all_uids_2, ["h"] * len(all_uids_2), mat_2)

        captured_cands.clear()
        monkeypatch.setitem(
            MOCK_RESPONSES,
            "DIAGNOSE_RERANK:judge_llm",
            DiagnoseRerankBatchOutput(
                decisions=[
                    DiagnoseRerankItem(
                        candidate_id="c01",
                        verdict="CONTRASTIVE_TRAP",
                        pedagogical_reason="辨析完全过桥加车长与整列火车完全在桥上减车长的分叉",
                    )
                ]
            ).model_dump(),
        )
        res_br = await diagnose_external_mistake_async(
            conn,
            settings,
            question_text=q_bridge_pass,
            grade_subject=GS,
            diagnosis_json=_simple_diag(
                answer="320",
                l2="火车过桥与错车",
                raw_l3="火车过桥车身长度补偿",
                scores=(2, 1, 1, 2),
                traps=["TRAP_BRIDGE_ON_VS_PASS"],
            ),
            config_dir=cfg_dir,
            vectors_dir=vec_dir,
            drafts_dir=drafts_dir,
            use_mock=True,
        )
        iso_br_uids = [c["uid"] for c in captured_cands if c["proposed_slot"] == "ISOMORPHIC"]
        ct_br_uids = [c["uid"] for c in captured_cands if c["proposed_slot"] == "CONTRASTIVE_TRAP"]
        assert "u_br_on_flip" not in iso_br_uids
        assert "u_br_on_flip" in ct_br_uids
        assert [x["question_uid"] for x in res_br["recommendations"]["contrastive_and_traps"]] == ["u_br_on_flip"]
    finally:
        conn.close()


async def _async_return(val: Any) -> Any:
    return val
