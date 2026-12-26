"""Rebuild the online example from the clean course, using the regular learning services."""

import shutil
import tempfile
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from backend.app.ai import GeneratedStructuredOutput
from backend.app.core.settings import Settings
from backend.app.db.models import Course, Question
from backend.app.models import LearningSessionTaskPhase, LearningSessionTaskStatus, QuestionValidationStatus
from backend.app.schemas.diagnostic import ObjectiveAnswerSchema
from backend.app.schemas.learning_session import LearningSessionCreate, LearningSessionTaskUpdate
from backend.app.schemas.practice import PracticeAnswerCreate
from backend.app.services.adaptive_practice_service import AdaptivePracticeService
from backend.app.services.diagnostic_experience_service import DiagnosticExperienceService
from backend.app.services.diagnostic_question_bank_service import DiagnosticQuestionBankService
from backend.app.services.diagnostic_question_generation import DiagnosticQuestionGenerationService
from backend.app.services.learning_plan_service import LearningPlanService
from backend.app.services.learning_session_service import LearningSessionService
from backend.app.services.learning_settlement_service import LearningSettlementService
from scripts.init_demo import FIXTURE, digest, validate

# Illustrative answers reconstructed from the observed outcome, not an export of private responses.
EXAMPLES = [
    (
        3,
        "访问数组时，为什么连续读取相邻元素可能更快？",
        "相邻元素可能在同一缓存块内",
        "数组总是只占一字节",
        "所有数据都在寄存器中",
        "每次读取都绕过缓存",
        "顺序访问体现空间局部性，邻近地址可能随同一个块载入。",
        "medium",
    ),
    (
        3,
        "循环中反复更新同一累加器，主要体现了哪一种访问规律？",
        "时间局部性",
        "空间局部性",
        "随机访问",
        "顺序预取",
        "累加器在短时间内被反复访问，符合时间局部性的定义。",
        "medium",
    ),
    (
        3,
        "一段程序反复访问同一地址，与顺序访问相邻地址相比，前者主要体现什么特征？",
        "近期使用的数据可能再次被使用",
        "每次访问的地址都不同",
        "访问顺序完全随机",
        "必须遍历整个数组",
        "同一地址在短时间内被反复访问，体现时间局部性。",
        "medium",
    ),
    (
        3,
        "同一段代码既反复访问计数器又按顺序读取数组，这两种行为分别体现了什么？",
        "时间局部性和空间局部性",
        "空间局部性和时间局部性",
        "两者都属于随机访问",
        "两者都只体现空间局部性",
        "反复访问计数器属于时间局部性，顺序读取数组属于空间局部性。",
        "medium",
    ),
    (
        6,
        "处理器访问的数据块尚未在上层缓存中，下一步应当怎样处理？",
        "从下层取回所需数据块",
        "直接读取上层的任意块",
        "忽略这次访问",
        "只修改缓存容量",
        "缺失时需从下层取块，必要时替换上层块。",
        "medium",
    ),
    (
        6,
        "一次 Cache 缺失后，填入新块时是否一定会替换旧块？",
        "不一定，可能存在空闲缓存行",
        "一定要清空所有组",
        "必须替换每一行",
        "缺失时禁止填入新块",
        "资料说明缺失时可能替换上层块，存在空闲行时可直接填入。",
        "medium",
    ),
    (
        6,
        "某组的缓存行全部占用，访问的新块应放入该组但没有命中。此时如何腾出空间？",
        "按替换策略选择一条牺牲行",
        "在其他组随意写入",
        "永久停止读取主存",
        "将所有组同时清空",
        "组内所有行均被占用且未命中时，需按替换策略选择牺牲行。",
        "hard",
    ),
]


def add_example(db, settings, node, stem, a, b, c, d, explanation, difficulty):
    class ExampleSource:
        def generate_structured(self, *, operation, messages, schema):
            draft = dict(
                question_type="single_choice",
                stem=stem,
                difficulty=difficulty,
                options=[{"key": key, "text": value} for key, value in zip("ABCD", (a, b, c, d), strict=True)],
                correct_answer=["A"],
                explanation=explanation,
                knowledge_node_ids=[node],
                source_refs=[{"material_id": 1, "source_reference": "全文"}],
            )
            return GeneratedStructuredOutput(
                schema.model_validate({"questions": [draft]}), "demo_example", "illustrative"
            )

    generator = DiagnosticQuestionGenerationService(db, settings, lambda _: ExampleSource())
    practice_only = stem != EXAMPLES[3][1]
    generator.generate_questions_for_node(
        owner_id=1,
        course_id=1,
        knowledge_node_id=node,
        question_type="single_choice",
        difficulty=difficulty,
        count=1,
        initial_status=QuestionValidationStatus.PENDING,
        practice_only=practice_only,
    )
    if not practice_only:
        with db.begin():
            qid = db.scalar(select(Question.id).where(Question.stem == stem))
        DiagnosticQuestionBankService(db, settings).approve(1, qid)


def practice(db, settings, node, count):
    service = LearningSessionService(db, settings)
    sid = service.create_for_configured_user(
        LearningSessionCreate(course_id=1, target_knowledge_node_id=node)
    ).session_id
    for phase in (LearningSessionTaskPhase.CONCEPT_LEARNING, LearningSessionTaskPhase.GUIDED_EXAMPLE):
        for status in (LearningSessionTaskStatus.IN_PROGRESS, LearningSessionTaskStatus.COMPLETED):
            service.update_task_for_configured_user(
                session_id=sid, phase=phase, payload=LearningSessionTaskUpdate(status=status)
            )
    engine = AdaptivePracticeService(db, settings)
    for _ in range(count):
        question = engine.start_or_next_for_configured_user(sid).current_question
        assert question is not None
        with db.begin():
            answer = db.get(Question, question.question_id).correct_answer
        engine.answer_for_configured_user(
            session_id=sid,
            assessment_question_id=question.assessment_question_id,
            payload=PracticeAnswerCreate(selected_options=answer),
        )
    db.expire_all()
    LearningSettlementService(db, settings).complete_for_configured_user(sid)


def build(path):
    settings = Settings(
        _env_file=None, database_url=f"sqlite+pysqlite:///{path}", llm_mode="mock", practice_basic_target=2
    )
    engine = create_engine(settings.database_url)
    with Session(engine, expire_on_commit=False) as db:
        for index, example in enumerate(EXAMPLES):
            if index not in (2, 3):
                add_example(db, settings, *example)
        practice(db, settings, 3, 2)
        settings = settings.model_copy(update={"practice_basic_target": 3})
        practice(db, settings, 6, 3)
        practice(db, settings, 3, 3)
        add_example(db, settings, *EXAMPLES[3])
        diagnostic = DiagnosticExperienceService(db, settings)
        assessment = diagnostic.start(diagnostic.create_or_resume(1).id)
        with db.begin():
            answers = {q.stem: q.correct_answer for q in db.scalars(select(Question))}
        for q in assessment.questions:
            correct = answers[q.stem]
            answer = ["B"] if q.stem.startswith(("某直接映射", "关于具有多个组", "某 Cache 采用全相联")) else correct
            diagnostic.save_response(
                assessment.id, q.assessment_question_id, ObjectiveAnswerSchema(selected_options=answer)
            )
        result = diagnostic.submit(assessment.id)
        assert result.correct_questions == 5 and len(assessment.questions) == 8
        plan = LearningPlanService(db, settings).generate_for_configured_user(1)
        assert plan.plan.target_node_id == 4 and len(plan.plan.tasks) == 2
        with db.begin():
            assert db.scalar(select(Question.id).where(Question.stem.contains("模拟题"))) is None
            db.get(Course, 1).description = "演示样例 · 已预置诊断和练习记录，可继续学习或查看进展。"
    engine.dispose()


if __name__ == "__main__":
    validate(FIXTURE)
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / "demo.sqlite3"
        shutil.copyfile(FIXTURE / "demo.sqlite3", snapshot)
        build(snapshot)
        target = FIXTURE / "online_progress.sqlite3"
        shutil.copyfile(snapshot, target)
        print("Update PROGRESS_SHA256 in backend/app/core/online_demo.py:", digest(target))
