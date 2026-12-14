import tempfile
import unittest
from pathlib import Path

from mcp.server.fastmcp.exceptions import ToolError

from lms_telkom_mcp.core.config import LMS_DOMAIN
from lms_telkom_mcp.services.quiz import (
    _clean_rich_text,
    get_quiz_info,
    get_quiz_review,
)
from tests.test_course import FakeLMSClient, FakeResponse

QUIZ_VIEW_50101_HTML = """<!DOCTYPE html>
<html>
<head><title>Pre-Test Pekan 10</title></head>
<body>
<ol class="breadcrumb m-0">
  <li class="breadcrumb-item">
    <a href="https://lms.telkomuniversity.ac.id/course/view.php?id=101"
       title="TEORI BAHASA DAN AUTOMATA XX1YY-00-REG01 [ABC]">ABC1DEF2-XX1YY-00-REG01</a>
  </li>
  <li class="breadcrumb-item">
    <a href="https://lms.telkomuniversity.ac.id/course/section.php?id=6010">Pekan 10: Context-Free Grammar</a>
  </li>
  <li class="breadcrumb-item"><span>Pre-Test Pekan 10</span></li>
</ol>
<section aria-label="Content" id="region-main">
  <span class="notifications" id="user-notifications"></span>
  <div class="activity-header" data-for="page-activity-header">
    <div class="activity-information" data-activityname="Pre-Test Pekan 10" data-region="activity-information">
      <div class="activity-dates" data-region="activity-dates">
        <div><strong>Opened:</strong> Saturday, 3 January 2026, 6:30 AM</div>
        <div><strong>Closes:</strong> Saturday, 3 January 2026, 6:30 PM</div>
      </div>
    </div>
    <div class="activity-description" id="intro">
      <p>Waktu pengerjaan 30 menit, maximum attempt 3 kali.</p>
    </div>
  </div>
  <div role="main">
    <div class="singlebutton quizstartbuttondiv">
      <form action="https://lms.telkomuniversity.ac.id/mod/quiz/startattempt.php" method="post">
        <input name="cmid" type="hidden" value="50101"/>
        <input name="sesskey" type="hidden" value="TestKey123"/>
        <button class="btn btn-primary" type="submit">Re-attempt quiz</button>
      </form>
    </div>
    <form action="https://lms.telkomuniversity.ac.id/mod/quiz/startattempt.php" id="mod_quiz_preflight_form" method="post">
      <div style="display: none;">
        <input name="cmid" type="hidden" value="50101"/>
        <input name="sesskey" type="hidden" value="TestKey123"/>
        <input name="_qf__mod_quiz_form_preflight_check_form" type="hidden" value="1"/>
      </div>
      <fieldset id="id_honestycheckheader">
        <div class="form-control-static" data-name="honestycheckmessage">
          Your attempt will have a time limit of 30 mins.
        </div>
      </fieldset>
      <input id="id_submitbutton" name="submitbutton" type="submit" value="Start attempt"/>
      <input data-cancel="1" id="id_cancel" name="cancel" type="submit" value="Cancel"/>
    </form>
    <div class="box py-3 quizinfo">
      <p class="text-start">Attempts allowed: 3</p>
      <p class="text-start">Time limit: 30 mins</p>
      <p class="text-start">Grading method: Highest grade</p>
    </div>
    <div class="box py-3 generalbox" id="feedback"><h3>Highest grade: 10.00 / 10.00.</h3></div>
    <h3>Your attempts</h3>
    <ul class="list-unstyled row">
      <li class="col">
        <div class="card h-100">
          <div class="card-header"><h4 class="card-title">Attempt 1</h4></div>
          <table class="generaltable generalbox quizreviewsummary mb-0">
            <tbody>
              <tr><th>Status</th><td>Finished</td></tr>
              <tr><th>Started</th><td>Saturday, 3 January 2026, 7:52 AM</td></tr>
              <tr><th>Completed</th><td>Saturday, 3 January 2026, 7:54 AM</td></tr>
              <tr><th>Duration</th><td>2 mins 3 secs</td></tr>
              <tr><th>Grade</th><td><b>10.00</b> out of 10.00 (<b>100</b>%)</td></tr>
            </tbody>
          </table>
          <div class="card-body">
            <a href="https://lms.telkomuniversity.ac.id/mod/quiz/review.php?attempt=900001&amp;cmid=50101">Review</a>
          </div>
        </div>
      </li>
    </ul>
  </div>
</section>
</body>
</html>
"""


# Sample 6: STACK quiz with Review not permitted and no review.php link
QUIZ_VIEW_50103_NOREVIEW_HTML = """<!DOCTYPE html>
<html><body>
<section aria-label="Content" id="region-main">
  <div class="activity-information" data-activityname="Latihan 2: Contoh kuis">
    <div class="activity-dates" data-region="activity-dates">
      <div><strong>Opened:</strong> Tuesday, 15 September 2026, 10:30 AM</div>
      <div><strong>Closed:</strong> Monday, 9 November 2026, 11:59 PM</div>
    </div>
  </div>
  <div role="main">
    <div class="box py-3 quizinfo"><p>Attempts allowed: 1</p></div>
    <div class="box py-3 generalbox" id="feedback"><h3>Your final grade for this quiz is 70.00/70.00.</h3></div>
    <div class="card h-100">
      <div class="card-header"><h4 class="card-title">Attempt 1</h4></div>
      <table class="generaltable generalbox quizreviewsummary mb-0">
        <tbody>
          <tr><th>Status</th><td>Finished</td></tr>
          <tr><th>Marks</th><td>35.00/35.00</td></tr>
          <tr><th>Grade</th><td><b>70.00</b> out of 70.00 (<b>100</b>%)</td></tr>
        </tbody>
      </table>
      <div class="card-body"><div><span class="noreviewmessage">Review not permitted</span></div></div>
    </div>
    <div class="box py-3 quizattempt">
      <p class="text-start">No more attempts are allowed</p>
      <div class="continuebutton">
        <form action="https://lms.telkomuniversity.ac.id/course/view.php" method="get">
          <input name="id" type="hidden" value="102"/>
          <button type="submit">Back to the course</button>
        </form>
      </div>
    </div>
  </div>
</section>
</body></html>
"""


HIDDEN_COURSE_REDIRECT_HTML = """
<section aria-label="Content" id="region-main">
  <span class="notifications" id="user-notifications">
    <div class="alert alert-danger" role="alert">
      <h5>Sorry, this activity is currently hidden</h5>
      <button class="close" type="button"><span class="sr-only">Dismiss this notification</span></button>
    </div>
  </span>
</section>
"""


SUMMARY_INCOMPLETE_HTML = f"""<!DOCTYPE html>
<html>
<head><script>M.mod_quiz.timer.init(Y, 905, false);</script></head>
<body>
<section id="region-main">
  <table class="generaltable quizsummaryofattempt">
    <tbody>
      <tr><td>i</td><td></td></tr>
      <tr><td><a href="https://{LMS_DOMAIN}/mod/quiz/attempt.php?attempt=900003&amp;cmid=50101">1</a></td><td>Answer saved</td></tr>
      <tr><td><a href="https://{LMS_DOMAIN}/mod/quiz/attempt.php?attempt=900003&amp;cmid=50101&amp;page=1">2</a></td><td>Not yet answered</td></tr>
    </tbody>
  </table>
  <p>This attempt must be submitted by Saturday, 3 January 2026, 8:22 AM.</p>
  <form method="post" action="https://{LMS_DOMAIN}/mod/quiz/processattempt.php">
    <input type="hidden" name="attempt" value="900003"/>
    <input type="hidden" name="finishattempt" value="1"/>
    <input type="hidden" name="timeup" value="0"/>
    <input type="hidden" name="slots" value=""/>
    <input type="hidden" name="cmid" value="50101"/>
    <input type="hidden" name="sesskey" value="SecretKey999"/>
    <button type="submit">Submit all and finish</button>
  </form>
</section>
</body></html>
"""


REVIEW_50101_HTML = """<!DOCTYPE html>
<html><body>
<section id="region-main">
  <table class="generaltable generalbox quizreviewsummary mb-0">
    <tbody>
      <tr><th>Status</th><td>Finished</td></tr>
      <tr><th>Duration</th><td>2 mins 3 secs</td></tr>
      <tr><th>Grade</th><td><b>10.00</b> out of 10.00 (<b>100</b>%)</td></tr>
    </tbody>
  </table>
  <div class="que multichoice deferredfeedback correct" id="question-900101-5">
    <div class="info">
      <h3 class="no">Question <span class="qno">1</span></h3>
      <div class="state">Correct</div>
      <div class="grade">Mark 1.00 out of 1.00</div>
    </div>
    <div class="content">
      <div class="formulation clearfix">
        <input name="q900101:5_:sequencecheck" type="hidden" value="3"/>
        <div class="qtext"><p>Contoh soal pilihan ganda …</p></div>
        <div class="answer">
          <div class="r0 correct">
            <input aria-labelledby="q900101:5_answer0_label" checked="checked" disabled="disabled" id="q900101:5_answer0" name="q900101:5_answer" type="radio" value="0"/>
            <div data-region="answer-label" id="q900101:5_answer0_label">
              <span class="answernumber">a. </span><div><p>Nilai &gt; 1 contoh</p></div>
            </div>
          </div>
          <div class="r1">
            <input aria-labelledby="q900101:5_answer1_label" disabled="disabled" id="q900101:5_answer1" name="q900101:5_answer" type="radio" value="1"/>
            <div data-region="answer-label" id="q900101:5_answer1_label">
              <span class="answernumber">b. </span><div><p>Nilai sama</p></div>
            </div>
          </div>
        </div>
      </div>
      <div class="outcome clearfix">
        <div class="feedback">
          <div class="specificfeedback">Your answer is correct.</div>
          <div class="rightanswer">The correct answer is: Nilai &gt; 1 contoh</div>
        </div>
      </div>
    </div>
  </div>
</section>
</body></html>
"""


class TestQuizInfo(unittest.TestCase):
    def test_get_quiz_info_remui_and_strictly_zero_posts_on_open_attempt(self):
        open_no_link_html = """
        <section id="region-main">
          <div class="activity-information" data-activityname="Quiz Open"></div>
          <div class="singlebutton quizstartbuttondiv">
            <form action="https://lms.telkomuniversity.ac.id/mod/quiz/startattempt.php" method="post">
              <input name="cmid" type="hidden" value="700"/>
              <input name="sesskey" type="hidden" value="abc"/>
              <button type="submit">Continue your attempt</button>
            </form>
          </div>
          <div class="card">
            <h4 class="card-title">Attempt 1</h4>
            <table class="quizreviewsummary">
              <tr><th>Status</th><td>In progress</td></tr>
            </table>
          </div>
        </section>
        """
        routes = {
            f"https://{LMS_DOMAIN}/mod/quiz/view.php?id=50101": FakeResponse(
                text=QUIZ_VIEW_50101_HTML
            ),
            f"https://{LMS_DOMAIN}/mod/quiz/view.php?id=700": FakeResponse(text=open_no_link_html),
        }
        client = FakeLMSClient(routes)

        info = get_quiz_info(client, 50101)
        self.assertEqual(info["course_id"], 101)
        self.assertEqual(info["course_code"], "ABC1DEF2-XX1YY-00-REG01")
        self.assertEqual(info["section_id"], 6010)
        self.assertEqual(info["section_name"], "Pekan 10: Context-Free Grammar")
        self.assertEqual(info["attempts_allowed"], 3)
        self.assertEqual(info["time_limit"], "30 mins")
        self.assertFalse(info["requires_seb"])
        self.assertFalse(info["has_in_progress_attempt"])
        self.assertEqual(info["attempts"][0]["attempt_id"], 900001)

        # Open attempt without visible attempt_id link: MUST NOT perform any POST!
        open_info = get_quiz_info(client, 700)
        self.assertTrue(open_info["has_in_progress_attempt"])
        self.assertIsNone(open_info["in_progress_attempt_id"])
        self.assertTrue(all(method == "GET" for method, _, _ in client.calls))

    def test_get_quiz_info_classic_table_seb_hidden_and_active_summary(self):
        classic_seb_html = f"""
        <section id="region-main">
          <div class="quizinfo"><p>This quiz has been configured so that students may only attempt it using the Safe Exam Browser.</p></div>
          <table class="generaltable quizattemptsummary">
            <thead><tr><th>Attempt</th><th>State</th><th>Grade / 100.00</th><th>Review</th></tr></thead>
            <tbody>
              <tr>
                <td>1</td>
                <td>In progress</td>
                <td>-</td>
                <td><a href="https://{LMS_DOMAIN}/mod/quiz/attempt.php?attempt=900003&amp;cmid=800">Continue</a></td>
              </tr>
            </tbody>
          </table>
        </section>
        """
        routes = {
            f"https://{LMS_DOMAIN}/mod/quiz/view.php?id=800": FakeResponse(text=classic_seb_html),
            f"https://{LMS_DOMAIN}/mod/quiz/summary.php?attempt=900003&cmid=800": FakeResponse(
                text=SUMMARY_INCOMPLETE_HTML
            ),
            f"https://{LMS_DOMAIN}/mod/quiz/view.php?id=50102": FakeResponse(
                status_code=200,
                url=f"https://{LMS_DOMAIN}/course/view.php?id=3",
                text=HIDDEN_COURSE_REDIRECT_HTML,
            ),
        }
        client = FakeLMSClient(routes)

        info = get_quiz_info(client, 800)
        self.assertTrue(info["requires_seb"])
        self.assertTrue(info["has_in_progress_attempt"])
        self.assertEqual(info["in_progress_attempt_id"], 900003)
        self.assertEqual(info["active_attempt_summary"]["total_questions"], 2)
        self.assertEqual(info["active_attempt_summary"]["answered_count"], 1)
        self.assertEqual(info["active_attempt_summary"]["unanswered_count"], 1)
        self.assertEqual(info["active_attempt_summary"]["time_remaining_seconds"], 905)
        self.assertEqual(
            info["active_attempt_summary"]["due_by"], "Saturday, 3 January 2026, 8:22 AM"
        )

        with self.assertRaisesRegex(ToolError, "currently hidden"):
            get_quiz_info(client, 50102)


class TestQuizReview(unittest.TestCase):
    def test_clean_rich_text_math_and_pre_indentation(self):
        raw = """
        <div>
          <span class="accesshide">Question text</span>
          <p>Rumus: 2<sup>n+1</sup> + n<sup>2</sup> + x<sub>i</sub> + T<sub>k-1</sub></p>
          <pre>if True:
    for j in range(3):
        print(j)</pre>
        </div>
        """
        cleaned = _clean_rich_text(raw)
        self.assertNotIn("Question text", cleaned)
        self.assertIn("2^{n+1} + n^2 + x_i + T_{k-1}", cleaned)
        self.assertIn("if True:\n    for j in range(3):\n        print(j)", cleaned)

    def test_review_modes(self):
        client = FakeLMSClient(
            {
                ("GET", f"https://{LMS_DOMAIN}/mod/quiz/view.php?id=50101"): FakeResponse(
                    text=QUIZ_VIEW_50101_HTML
                ),
                (
                    "GET",
                    f"https://{LMS_DOMAIN}/mod/quiz/review.php?attempt=900001&cmid=50101&showall=1",
                ): FakeResponse(text=REVIEW_50101_HTML),
                ("GET", f"https://{LMS_DOMAIN}/mod/quiz/view.php?id=50103"): FakeResponse(
                    text=QUIZ_VIEW_50103_NOREVIEW_HTML
                ),
                (
                    "GET",
                    f"https://{LMS_DOMAIN}/mod/quiz/review.php?attempt=444&cmid=50102&showall=1",
                ): FakeResponse(
                    status_code=303,
                    headers={"Location": f"https://{LMS_DOMAIN}/course/view.php?id=3"},
                ),
                ("GET", f"https://{LMS_DOMAIN}/course/view.php?id=3"): FakeResponse(
                    text=HIDDEN_COURSE_REDIRECT_HTML
                ),
                (
                    "GET",
                    f"https://{LMS_DOMAIN}/mod/quiz/review.php?attempt=555&cmid=50101&showall=1",
                ): FakeResponse(
                    status_code=303,
                    headers={"Location": f"https://{LMS_DOMAIN}/login/index.php"},
                ),
            }
        )

        # 1. Full review (Sample 1/2b) with disabled inputs & outcomes
        rev_ok = get_quiz_review(client, 50101, download_media=False)
        self.assertTrue(rev_ok["review_permitted"])
        self.assertEqual(rev_ok["attempt_id"], 900001)
        self.assertEqual(rev_ok["questions"][0]["current_answer"], "a")
        self.assertIn("Nilai > 1 contoh", rev_ok["questions"][0]["right_answer"])

        # 2. Review not permitted with attempt_id=None (Sample 6 STACK quiz)
        rev_none = get_quiz_review(client, 50103)
        self.assertFalse(rev_none["review_permitted"])
        self.assertIsNone(rev_none["attempt_id"])
        self.assertEqual(rev_none["summary"]["marks"], "35.00/35.00")

        # 3. Review 303 redirect to course/view.php (Sample 4)
        rev_303 = get_quiz_review(client, 50102, attempt_id=444)
        self.assertFalse(rev_303["review_permitted"])
        self.assertIn("currently hidden", rev_303["reason"])

        # 4. Review 303 redirect to /login/ raises auth error!
        with self.assertRaisesRegex(RuntimeError, "LMS session expired"):
            get_quiz_review(client, 50101, attempt_id=555)

    def test_review_dump_and_latest_attempt_pick(self):
        with tempfile.TemporaryDirectory() as tmp:
            review_client = FakeLMSClient(
                {
                    f"https://{LMS_DOMAIN}/mod/quiz/review.php?attempt=900001&cmid=50101&showall=1": FakeResponse(
                        text=REVIEW_50101_HTML
                    ),
                }
            )

            rev_dump = Path(tmp) / "rev_html"
            r_json = get_quiz_review(
                review_client,
                50101,
                attempt_id=900001,
                dump_html_dir=rev_dump,
                download_media=False,
            )
            self.assertTrue((rev_dump / "page_0.html").is_file())
            self.assertTrue(Path(r_json["questions"][0]["raw_html_path"]).is_file())

        # RemUI renders multi-attempt cards newest-first (Attempt 2 before Attempt 1);
        # get_quiz_review without --attempt must pick Attempt 2 (highest attempt_number), NOT finished[-1]!
        remui_multi_view = """
        <section id="region-main">
          <div class="card"><div class="card-header"><h4>Attempt 2</h4></div>
            <table class="quizreviewsummary"><tr><th>Status</th><td>Finished</td></tr></table>
            <div class="card-body"><a href="https://lms.telkomuniversity.ac.id/mod/quiz/review.php?attempt=900002&amp;cmid=50101">Review</a></div>
          </div>
          <div class="card"><div class="card-header"><h4>Attempt 1</h4></div>
            <table class="quizreviewsummary"><tr><th>Status</th><td>Finished</td></tr></table>
            <div class="card-body"><a href="https://lms.telkomuniversity.ac.id/mod/quiz/review.php?attempt=900001&amp;cmid=50101">Review</a></div>
          </div>
        </section>
        """
        multi_rev_client = FakeLMSClient(
            {
                ("GET", f"https://{LMS_DOMAIN}/mod/quiz/view.php?id=50101"): FakeResponse(
                    text=remui_multi_view
                ),
                (
                    "GET",
                    f"https://{LMS_DOMAIN}/mod/quiz/review.php?attempt=900002&cmid=50101&showall=1",
                ): FakeResponse(text=REVIEW_50101_HTML),
            }
        )
        rev_latest = get_quiz_review(multi_rev_client, 50101, download_media=False)
        self.assertEqual(rev_latest["attempt_id"], 900002)


if __name__ == "__main__":
    unittest.main()


def test_question_text_keeps_formulas_and_blanks():
    from bs4 import BeautifulSoup

    from lms_telkom_mcp.services.quiz import _clean_rich_text, _question_text

    tex = '<img class="texrender" alt="{}" src="/filter/tex/pix.php/a.svg">'
    node = BeautifulSoup(
        f"<div>Given {tex.format('a<sup')} and x<sup>{tex.format('n^2')}</sup>: "
        '<label class="sr-only">Blank 1</label><select name="q1:2_p1"><option>A</option>'
        '<option>B</option></select> = <input type="text" name="q1:2_ans1">'
        '<input type="hidden" name="q1:2_x" value="hid"><button name="q1:2_-submit">Check</button></div>',
        "html.parser",
    )
    assert _question_text(node, "q1:2_") == "Given $a<sup$ and x^{$n^2$}: [p1] = [ans1]"
    label = BeautifulSoup(f"<label>{tex.format('n^2')}</label>", "html.parser")
    assert _clean_rich_text(label) == "$n^2$"
