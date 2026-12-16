"""Made-up documents and a toy embedding for the SPEC-004 tests (no model, no network)."""

from __future__ import annotations

SPACE = "knowledge-base"

# Invented notes: none of this is the owner's content.
DOCS = {
    "ops/backup.md": (
        "# นโยบายสำรองข้อมูล\n\n"
        "ฐานข้อมูล Postgres ถูกสำรองทุกคืนเวลา 02:00 แล้วเข้ารหัสส่งไปเก็บที่ Cloudflare R2 "
        "และทำสำเนาไว้ที่เครื่อง beelink อีกหนึ่งชุด\n"
    ),
    "finance/pricing.md": (
        "# ราคาแพ็กเกจ\n\n"
        "แพ็กเกจเริ่มต้นราคา 4,900 บาทต่อเดือน รวมการดูแลเว็บไซต์และรายงานประจำเดือน\n"
    ),
    "health/sleep.md": (
        "# บันทึกการนอน\n\nเข้านอนก่อนห้าทุ่มและตื่นหกโมงเช้า งดกาแฟหลังบ่ายสองโมง\n"
    ),
    "travel/chiangmai.md": (
        "# แผนเที่ยวเชียงใหม่\n\nจองที่พักย่านนิมมาน เช่ามอเตอร์ไซค์ แล้วขึ้นดอยสุเทพตอนเช้า\n"
    ),
    "notes/deploy.md": (
        "# Deploy checklist\n\n"
        "Run the tests, build the image, deploy to Railway and check the health endpoint.\n"
    ),
    "en/disaster-recovery.md": (
        "# Disaster recovery\n\n"
        "Nightly encrypted dumps are copied offsite; restore drills run every quarter.\n"
    ),
}

# The toy embedding: one axis per idea, with Thai and English words for it. It stands in for
# the real model so the vector path is tested everywhere; tests/test_embedder.py runs the
# real model where it is installed.
IDEAS = (
    ("กู้คืน", "recovery", "restore"),
    ("สำรอง", "backup", "dumps"),
    ("ราคา", "price", "บาท"),
    ("นอน", "sleep", "กาแฟ"),
    ("เที่ยว", "travel", "ที่พัก"),
    ("deploy", "ปล่อย", "railway"),
    ("เซิร์ฟเวอร์", "disaster", "server"),
    ("ประชุม", "meeting", "agenda"),
)
TOY_MODEL = "toy/ideas@test"


def toy_vector(text: str) -> list[float]:
    lowered = text.lower()
    return [0.05 + sum(lowered.count(word) for word in words) for words in IDEAS]
