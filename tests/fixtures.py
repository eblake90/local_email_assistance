"""Made-up emails in the same file format as the public Enron archive, for the tests.

Every name, company and address here is fictional. Nothing from the real archive is in the repository.
"""
from __future__ import annotations

import io
import random
import tarfile
from pathlib import Path

PEOPLE = [("Maria", "Camilleri"), ("Tom", "Reed"), ("Priya", "Shah"), ("Luca", "Borg"), ("Anna", "Vella"),
          ("Sam", "Okafor"), ("Nina", "Farrugia"), ("Owen", "Hart"), ("Ines", "Costa"), ("Mark", "Zammit")]
ME = ("Dana", "Whitfield")

TOPICS = [
    ("Meeting next week",
     "Can we move our review meeting to {day} afternoon? I have a clash in the morning.",
     "Yes, {day} afternoon works for me. I have booked the small room for 3 pm."),
    ("Invoice {n} still unpaid",
     "Our records show invoice {n} for the March delivery is still open. Could you tell me when it will be paid?",
     "Thanks for the reminder. Invoice {n} was approved yesterday and will be paid in this week's run."),
    ("Contract draft comments",
     "Attached is the revised supply contract. Please check clause 7 on delivery dates before we sign.",
     "I read clause 7 and it is fine with one change: delivery within 10 working days, not 5. Please update it."),
    ("Forecast numbers for {day}",
     "Could you send me the demand forecast for the coming month? I need it for the planning call on {day}.",
     "The forecast is attached. Demand is about 4 percent above last month; I will explain on the call."),
    ("Access to the reporting system",
     "I cannot log in to the reporting system since the password change. Who can reset my access?",
     "I asked IT to reset it. You should get a new temporary password within the hour."),
    ("Holiday request",
     "I would like to take leave from the 12th to the 16th. Is that fine with the team plan?",
     "That is fine, nobody else is away that week. Please add it to the shared calendar."),
    ("Price quote for {n} units",
     "We are interested in {n} units. Can you send a quote with delivery to Valletta included?",
     "Quote attached for {n} units with delivery included. The price holds for 30 days."),
    ("Weekly status update",
     "Here is the weekly status. All tasks are on track except the data migration, which is two days late.",
     "Thanks. Please tell me on {day} whether the migration has caught up or needs more people."),
]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]


def message(i: int, rnd: random.Random) -> tuple[str, bytes]:
    first, last = PEOPLE[i % len(PEOPLE)]
    subject, ask, answer = TOPICS[i % len(TOPICS)]
    fill = {"day": rnd.choice(DAYS), "n": 1000 + i * 7}
    subject, ask, answer = subject.format(**fill), ask.format(**fill), answer.format(**fill)
    me = f"{ME[0].lower()}.{ME[1].lower()}@example.com"
    text = (
        f"Message-ID: <{i}.1075855687.JavaMail.test@example>\n"
        f"Date: Tue, {1 + i % 27} May 2001 16:{i % 60:02d}:00 -0700 (PDT)\n"
        f"From: {me}\n"
        f"To: {first.lower()}.{last.lower()}@example.com\n"
        f"Subject: RE: {subject}\n"
        "Mime-Version: 1.0\nContent-Type: text/plain; charset=us-ascii\nContent-Transfer-Encoding: 7bit\n"
        f"X-From: {ME[1]}, {ME[0]}\nX-To: {last}, {first}\nX-cc: \nX-bcc: \n"
        f"X-Folder: \\{ME[1]}_{ME[0]}\\Sent Items\nX-Origin: {ME[1]}-{ME[0][0]}\nX-FileName: test.pst\n"
        "\n"
        f"{first},\n\n{answer}\n\n{ME[0]}\n\n"
        " -----Original Message-----\n"
        f"From: \t{last}, {first}  \n"
        f"Sent:\tMonday, May {1 + i % 27}, 2001 9:{i % 60:02d} AM\n"
        f"To:\t{ME[1]}, {ME[0]}\n"
        f"Subject:\t{subject}\n"
        "\n"
        f"{ME[0]},\n\n{ask} (ref {i})\n\nRegards,\n{first} {last}\n"
    )
    return f"maildir/{ME[1].lower()}-{ME[0][0].lower()}/sent_items/{i}.", text.encode()


def not_a_reply(i: int) -> tuple[str, bytes]:
    text = (f"Message-ID: <n{i}@example>\nDate: Tue, 1 May 2001 10:00:00 -0700 (PDT)\nFrom: news@example.com\n"
            f"To: all@example.com\nSubject: Newsletter {i}\n\nThis is a newsletter with no reply in it.\n")
    return f"maildir/whitfield-d/inbox/n{i}.", text.encode()


def make_archive(path: Path, pairs: int = 60, seed: int = 7) -> Path:
    """A small .tar.gz laid out like enron_mail_20150507.tar.gz."""
    rnd = random.Random(seed)
    with tarfile.open(path, "w:gz") as tar:
        items = [message(i, rnd) for i in range(pairs)] + [not_a_reply(i) for i in range(10)]
        items.append(message(0, random.Random(seed)))            # the same exchange saved twice: must be dropped
        items[-1] = ("maildir/reed-t/inbox/dup.", items[-1][1])
        for name, raw in items:
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return path
