from pathlib import Path

import pymupdf

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures"

LECTURE = [
    (
        "Distributed Systems: Introduction",
        "A distributed system is a collection of independent computers that appears to its users "
        "as a single coherent system. Key challenges include partial failure, concurrency and "
        "the absence of a global clock.",
    ),
    (
        "Message Queues and Event Brokers",
        "A message broker decouples producers from consumers. Delivery guarantees range from "
        "at-most-once to at-least-once; exactly-once effects require idempotent consumers.",
    ),
    (
        "Event-Driven Architecture",
        "Components communicate by publishing and reacting to events. The transactional outbox "
        "pattern makes a state change and its event atomic.",
    ),
]


def lecture() -> None:
    doc = pymupdf.open()
    for title, body in LECTURE:
        page = doc.new_page()
        page.insert_text((72, 90), title, fontsize=18)
        page.insert_textbox(pymupdf.Rect(72, 120, 520, 400), body, fontsize=11)
    doc.save(OUT / "lecture_sample.pdf")
    doc.close()


def blank() -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.draw_rect(pymupdf.Rect(100, 100, 300, 300), color=(0, 0, 0))
    doc.save(OUT / "no_text.pdf")
    doc.close()


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    lecture()
    blank()
