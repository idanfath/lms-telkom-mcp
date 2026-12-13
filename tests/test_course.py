import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lms_telkom_mcp.core.client import (
    LMSClient,
    assert_authenticated_lms_response,
    ensure_quiz_cache_dir,
    extract_filename_from_url,
    normalize_lms_url,
    parse_content_disposition_filename,
    redact_html_secrets,
    safe_resolve_target_path,
)
from lms_telkom_mcp.core.config import LMS_DOMAIN
from lms_telkom_mcp.services.course import (
    discover_course_files,
    download_course_files,
    get_course_sections,
    get_section_by_id,
    parse_course_sections_html,
)


class FakeResponse:
    def __init__(self, status_code=200, text="", content=b"", url="", headers=None, history=None):
        self.status_code = status_code
        self.text = text
        self._content = content if content else text.encode("utf-8")
        self.url = url
        self.headers = headers or {}
        self.history = history or []
        self.closed = False

    def iter_content(self, chunk_size=65536):
        data = self._content
        for i in range(0, len(data), chunk_size):
            yield data[i : i + chunk_size]

    def close(self):
        self.closed = True


class FakeLMSClient:
    """100% offline mock LMSClient recording every GET/POST without touching network."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []

    def get(self, url, **kwargs):
        norm_url = normalize_lms_url(url)
        self.calls.append(("GET", norm_url, kwargs))
        handler = self.routes.get(("GET", norm_url)) or self.routes.get(norm_url)
        if handler is None:
            raise AssertionError(f"Unexpected offline GET: {norm_url}")
        res = handler(norm_url, kwargs) if callable(handler) else handler
        if not res.url:
            res.url = norm_url
        return res

    def post(self, url, **kwargs):
        norm_url = normalize_lms_url(url)
        self.calls.append(("POST", norm_url, kwargs))
        handler = self.routes.get(("POST", norm_url))
        if handler is None:
            raise AssertionError(f"Unexpected offline POST: {norm_url}")
        res = handler(norm_url, kwargs) if callable(handler) else handler
        if not res.url:
            res.url = norm_url
        return res


REMUI_COURSE_VIEW_HTML = """<!DOCTYPE html>
<html>
<head><title>Course: ABC1DEF2-XX1YY-00-REG01 | LMS</title></head>
<body>
<ol class="breadcrumb m-0">
  <li class="breadcrumb-item">
    <a href="https://lms.telkomuniversity.ac.id/course/view.php?id=101"
       title="TEORI BAHASA DAN AUTOMATA XX1YY-00-REG01 [ABC]">ABC1DEF2-XX1YY-00-REG01</a>
  </li>
</ol>
<section aria-label="Content" id="region-main">
  <div class="course-content">
    <ul class="topics" data-for="course_sectionlist">
      <li class="section course-section main clearfix" data-for="section" data-id="6000" data-number="0" id="section-0">
        <div class="course-section-header d-flex" data-for="section_title" data-id="6000" data-number="0">
          <h3 class="sectionname"><a href="https://lms.telkomuniversity.ac.id/course/section.php?id=6000">General</a></h3>
        </div>
        <div class="content">
          <ul class="section m-0 p-0" data-for="cmlist">
            <li class="activity activity-wrapper label modtype_label" data-for="cmitem" data-id="50202" id="module-50202">
              <div class="activity-item" data-activityname="LINK PENTING">
                <div class="activity-altcontent">
                  <a href="https://telkomuniversityofficial-my.sharepoint.com/:b:/g/personal/guide">Buku Panduan SharePoint</a>
                  <a href="https://lms.telkomuniversity.ac.id/pluginfile.php/100/mod_label/intro/Kontrak%20Kuliah.pdf">Kontrak Kuliah</a>
                </div>
              </div>
            </li>
            <li class="activity activity-wrapper resource modtype_resource" data-for="cmitem" data-id="50301" id="module-50301">
              <div class="activity-item" data-activityname="RPS Semester">
                <div class="activityname">
                  <a class="aalink" href="https://lms.telkomuniversity.ac.id/mod/resource/view.php?id=50301">
                    <span class="instancename">RPS Semester <span class="accesshide"> File</span></span>
                  </a>
                </div>
              </div>
            </li>
          </ul>
        </div>
      </li>

      <li class="section course-section main clearfix" data-for="section" data-id="6001" data-number="1" id="section-1">
        <div class="course-section-header d-flex" data-for="section_title" data-id="6001" data-number="1">
          <h3 class="sectionname">
            <a href="https://lms.telkomuniversity.ac.id/course/section.php?id=6001">Pekan 1: Pendahuluan &amp; Hirarki Chomsky</a>
          </h3>
        </div>
        <div class="content">
          <div class="summarytext">
            <h4>Slide:</h4>
            <p><a href="https://lms.telkomuniversity.ac.id/pluginfile.php/700001/course/section/6001/1.%20Pendahuluan_TBA.pdf">https://lms.telkomuniversity.ac.id/pluginfile.php/700001/course/section/6001/1.%20Pendahuluan_TBA.pdf</a></p>
          </div>
          <ul class="section m-0 p-0" data-for="cmlist">
            <li class="activity activity-wrapper resource modtype_resource" data-for="cmitem" data-id="50302" id="module-50302">
              <div class="activity-item" data-activityname="Slide Pekan 1">
                <div class="activityname">
                  <a class="aalink" href="https://lms.telkomuniversity.ac.id/mod/resource/view.php?id=50302">
                    <span class="instancename">Slide Pekan 1 <span class="accesshide"> File</span></span>
                  </a>
                </div>
              </div>
            </li>
            <li class="activity activity-wrapper folder modtype_folder" data-for="cmitem" data-id="50303" id="module-50303">
              <div class="activity-item" data-activityname="Referensi Pekan 1">
                <div class="activityname">
                  <a class="aalink" href="https://lms.telkomuniversity.ac.id/mod/folder/view.php?id=50303">
                    <span class="instancename">Referensi Pekan 1 <span class="accesshide"> Folder</span></span>
                  </a>
                </div>
              </div>
            </li>
          </ul>
        </div>
      </li>

      <!-- Section 10 rendered as summary link WITHOUT inline cmlist (tests section.php hydration) -->
      <li class="section course-section main clearfix" data-for="section" data-id="6010" data-number="10" id="section-10">
        <div class="course-section-header d-flex" data-for="section_title" data-id="6010" data-number="10">
          <h3 class="sectionname">
            <a href="https://lms.telkomuniversity.ac.id/course/section.php?id=6010">Pekan 10: Context-Free Grammar</a>
          </h3>
        </div>
      </li>
    </ul>
  </div>
</section>
</body>
</html>
"""

REMUI_SINGLE_SECTION_6010_HTML = """<!DOCTYPE html>
<html>
<head><title>Section: Pekan 10 | LMS</title></head>
<body>
<ol class="breadcrumb m-0">
  <li class="breadcrumb-item">
    <a href="https://lms.telkomuniversity.ac.id/course/view.php?id=101"
       title="TEORI BAHASA DAN AUTOMATA XX1YY-00-REG01 [ABC]">ABC1DEF2-XX1YY-00-REG01</a>
  </li>
  <li class="breadcrumb-item"><span>Pekan 10: Context-Free Grammar</span></li>
</ol>
<section aria-label="Content" id="region-main">
  <div class="course-content">
    <ul class="topics" data-for="course_sectionlist"></ul>
    <div class="single-section">
      <ul class="topics">
        <li class="section course-section main clearfix" data-for="section" data-id="6010" data-number="10" id="section-10">
          <div class="section-item">
            <div class="course-section-header d-flex" data-for="section_title" data-id="6010" data-number="10"></div>
            <div class="content" id="coursecontentcollapse10">
              <div class="summarytext">
                <p><a href="https://lms.telkomuniversity.ac.id/pluginfile.php/700001/course/section/6010/10.%20Context%20Free%20Grammar.pdf">https://lms.telkomuniversity.ac.id/pluginfile.php/700001/course/section/6010/10.%20Context%20Free%20Grammar.pdf</a></p>
                <div><a href="https://drive.google.com/drive/folders/exampleFolderId?usp=sharing">https://drive.google.com/</a></div>
              </div>
              <ul class="section m-0 p-0 img-text d-block" data-for="cmlist">
                <li class="activity activity-wrapper page modtype_page hasinfo" data-for="cmitem" data-id="50201" id="module-50201">
                  <div class="activity-item" data-activityname="Presensi pekan 10: Context-Free Grammar">
                    <div class="activityname">
                      <a class="aalink" href="https://lms.telkomuniversity.ac.id/mod/page/view.php?id=50201">
                        <span class="instancename">Presensi pekan 10: Context-Free Grammar <span class="accesshide"> Page</span></span>
                      </a>
                    </div>
                  </div>
                </li>
                <li class="activity activity-wrapper quiz modtype_quiz hasinfo" data-for="cmitem" data-id="50101" id="module-50101">
                  <div class="activity-item" data-activityname="Pre-Test Pekan 10">
                    <div class="activityname">
                      <a class="aalink" href="https://lms.telkomuniversity.ac.id/mod/quiz/view.php?id=50101">
                        <span class="instancename">Pre-Test Pekan 10 <span class="accesshide"> Quiz</span></span>
                      </a>
                    </div>
                    <div class="activity-dates" data-region="activity-dates">
                      <div><strong>Opened:</strong> Saturday, 3 January 2026, 6:30 AM</div>
                      <div><strong>Closes:</strong> Saturday, 3 January 2026, 6:30 PM</div>
                    </div>
                  </div>
                </li>
              </ul>
            </div>
          </div>
        </li>
      </ul>
    </div>
  </div>
</section>
</body>
</html>
"""


class TestClientHelpers(unittest.TestCase):
    def test_normalize_lms_url_and_domain_lock(self):
        self.assertEqual(
            normalize_lms_url("/course/view.php?id=101&amp;section=1"),
            f"https://{LMS_DOMAIN}/course/view.php?id=101&section=1",
        )
        self.assertEqual(
            normalize_lms_url(
                "review.php?attempt=900001&amp;cmid=50101",
                base_url=f"https://{LMS_DOMAIN}/mod/quiz/view.php?id=50101",
            ),
            f"https://{LMS_DOMAIN}/mod/quiz/review.php?attempt=900001&cmid=50101",
        )
        # Cleartext LMS links are upgraded so MoodleSession never travels over http.
        self.assertEqual(
            normalize_lms_url(f"http://{LMS_DOMAIN}/pluginfile.php/1/a.pdf"),
            f"https://{LMS_DOMAIN}/pluginfile.php/1/a.pdf",
        )
        self.assertEqual(
            normalize_lms_url(f"http://{LMS_DOMAIN}:80/mod/resource/view.php?id=5"),
            f"https://{LMS_DOMAIN}/mod/resource/view.php?id=5",
        )
        for bad in (
            "https://evil.example.com/steal",
            "https://drive.google.com/drive/folders/abc",
            "javascript:alert(1)",
            "",
            None,
        ):
            with self.assertRaises(ValueError):
                normalize_lms_url(bad)

    def test_lms_client_never_sends_cookies_off_domain(self):
        with mock.patch("lms_telkom_mcp.core.client.RestrictedSession") as mock_sess_cls:
            mock_sess = mock_sess_cls.return_value
            mock_sess.headers = {}
            mock_sess.cookies = mock.MagicMock()
            client = LMSClient(session_token="fake_session_token")

            with self.assertRaises(ValueError):
                client.get("https://evil.example.com/leak")
            with self.assertRaises(ValueError):
                client.post("https://login.microsoftonline.com/common/oauth2")

            mock_sess.get.assert_not_called()
            mock_sess.post.assert_not_called()

    def test_reject_ambiguous_authorities_before_sign_in(self):
        with self.assertRaises(ValueError):
            normalize_lms_url(f"https://user@{LMS_DOMAIN}/")

    def test_assert_authenticated_lms_response(self):
        for login_url in (
            f"https://{LMS_DOMAIN}/login/index.php",
            f"https://{LMS_DOMAIN}/auth/oidc/?source=loginpage",
            "https://login.microsoftonline.com/tenant/oauth2/authorize",
        ):
            with self.assertRaisesRegex(RuntimeError, "LMS session expired"):
                assert_authenticated_lms_response(FakeResponse(status_code=200, url=login_url))
            with self.assertRaisesRegex(RuntimeError, "LMS session expired"):
                assert_authenticated_lms_response(
                    FakeResponse(status_code=303, headers={"Location": login_url})
                )

        with self.assertRaisesRegex(RuntimeError, "Not enrolled"):
            assert_authenticated_lms_response(
                FakeResponse(
                    status_code=303,
                    headers={"Location": f"https://{LMS_DOMAIN}/enrol/index.php?id=99"},
                )
            )

    def test_safe_resolve_target_path_traversal_and_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            used = set()
            # Traversal & degenerate names
            p_trav = safe_resolve_target_path(tmp, "../../etc/passwd", used_paths=used)
            self.assertEqual(p_trav.parent, Path(tmp).resolve())
            self.assertEqual(p_trav.name, "passwd")

            p_win = safe_resolve_target_path(tmp, "..\\..\\Windows\\win.ini", used_paths=used)
            self.assertEqual(p_win.name, "win.ini")

            for empty_like in ("", ".", "..", "/", "\x00\r\n"):
                p_def = safe_resolve_target_path(tmp, empty_like, used_paths=set())
                self.assertEqual(p_def.name, "download.bin")

            # RFC 5987 Content-Disposition
            cd = "attachment; filename=\"fallback.pdf\"; filename*=UTF-8''10.%20Context%20Free%20Grammar.pdf"
            self.assertEqual(parse_content_disposition_filename(cd), "10. Context Free Grammar.pdf")
            self.assertEqual(
                extract_filename_from_url(
                    f"https://{LMS_DOMAIN}/pluginfile.php/700001/course/section/6010/10.%20Context%20Free%20Grammar.pdf"
                ),
                "10. Context Free Grammar.pdf",
            )

            # Collision disambiguation with prefix_on_collision and _2, _3
            c1 = safe_resolve_target_path(
                tmp, "slide.pdf", prefix_on_collision="sec1", used_paths=used
            )
            c2 = safe_resolve_target_path(
                tmp, "slide.pdf", prefix_on_collision="sec2", used_paths=used
            )
            c3 = safe_resolve_target_path(
                tmp, "slide.pdf", prefix_on_collision="sec2", used_paths=used
            )
            self.assertEqual(c1.name, "slide.pdf")
            self.assertEqual(c2.name, "sec2_slide.pdf")
            self.assertEqual(c3.name, "sec2_slide_2.pdf")

            # Symlink escape check
            outside = Path(tmp).parent / f"outside_{os.getpid()}.txt"
            evil_link = Path(tmp) / "evil.pdf"
            evil_link.symlink_to(outside)
            with self.assertRaises(ValueError):
                safe_resolve_target_path(tmp, "evil.pdf")

    def test_redact_html_secrets_and_private_cache_dir(self):
        raw_html = (
            '<script>M.cfg = {"wwwroot":"https://lms","sesskey":"TestKey123"};</script>'
            "<script>var cfg2 = {sesskey: 'UnquotedJsKey777', other: 1};</script>"
            '<input name="sesskey" type="hidden" value="TestKey123"/>'
            '<input type="hidden" value="AbCdEf123" name="sesskey">'
            '<input type="hidden" value="qaid=1&amp;sesskey=TestKey123&amp;newstate="/>'
        )
        scrubbed = redact_html_secrets(raw_html)
        self.assertNotIn("TestKey123", scrubbed)
        self.assertNotIn("AbCdEf123", scrubbed)
        self.assertNotIn("UnquotedJsKey777", scrubbed)
        self.assertIn('"sesskey":"REDACTED"', scrubbed)
        self.assertIn("sesskey: 'REDACTED'", scrubbed)
        self.assertIn("sesskey=REDACTED&amp;newstate=", scrubbed)
        self.assertIn('value="REDACTED"', scrubbed)

        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp) / "lms-cache"
            att_dir = ensure_quiz_cache_dir(50101, 900001, cache_root=cache_root)
            self.assertTrue(att_dir.is_dir())
            self.assertEqual(
                att_dir,
                cache_root / "quiz" / "quiz-50101" / "attempt-900001",
            )
            self.assertEqual(stat.S_IMODE(att_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(att_dir.parent.stat().st_mode), 0o700)


class TestCourseModule(unittest.TestCase):
    def test_parse_single_section_html_and_view_html(self):
        sec_data = parse_course_sections_html(REMUI_SINGLE_SECTION_6010_HTML, 101)
        self.assertEqual(sec_data["course_id"], 101)
        self.assertEqual(sec_data["course_code"], "ABC1DEF2-XX1YY-00-REG01")
        self.assertEqual(len(sec_data["sections"]), 1)

        s10 = sec_data["sections"][0]
        self.assertEqual(s10["id"], 6010)
        self.assertEqual(s10["number"], 10)
        self.assertEqual(s10["name"], "Pekan 10: Context-Free Grammar")
        self.assertEqual(len(s10["summary_files"]), 1)
        self.assertEqual(s10["summary_files"][0]["name"], "10. Context Free Grammar.pdf")
        self.assertEqual(len(s10["external_links"]), 1)
        self.assertIn("drive.google.com", s10["external_links"][0]["url"])

        acts = s10["activities"]
        self.assertEqual(len(acts), 2)
        self.assertEqual(acts[0]["cmid"], 50201)
        self.assertEqual(acts[0]["modtype"], "page")
        self.assertEqual(acts[0]["name"], "Presensi pekan 10: Context-Free Grammar")
        self.assertEqual(acts[1]["cmid"], 50101)
        self.assertEqual(acts[1]["modtype"], "quiz")
        self.assertEqual(acts[1]["name"], "Pre-Test Pekan 10")
        self.assertEqual(acts[1]["dates"]["opened"], "Saturday, 3 January 2026, 6:30 AM")
        self.assertEqual(acts[1]["dates"]["closes"], "Saturday, 3 January 2026, 6:30 PM")

    def test_get_course_sections_matches_id_then_number_and_hydrates_single_section(self):
        routes = {
            f"https://{LMS_DOMAIN}/course/view.php?id=101": FakeResponse(
                text=REMUI_COURSE_VIEW_HTML
            ),
            f"https://{LMS_DOMAIN}/course/section.php?id=6010": FakeResponse(
                text=REMUI_SINGLE_SECTION_6010_HTML
            ),
        }
        client = FakeLMSClient(routes)

        # Match by section database ID 6010
        by_id = get_course_sections(client, 101, section_filter=6010)
        self.assertEqual(len(by_id["sections"]), 1)
        self.assertEqual(by_id["sections"][0]["id"], 6010)
        self.assertEqual(by_id["sections"][0]["name"], "Pekan 10: Context-Free Grammar")
        self.assertEqual(len(by_id["sections"][0]["activities"]), 2)

        # Match by section number 10 (fallback when no section has id==10)
        by_num = get_course_sections(client, 101, section_filter=10)
        self.assertEqual(len(by_num["sections"]), 1)
        self.assertEqual(by_num["sections"][0]["id"], 6010)

    def test_discover_and_download_course_files_section_first_and_resource_modes(self):
        redirect_resp = FakeResponse(
            status_code=303,
            headers={
                "Location": f"https://{LMS_DOMAIN}/pluginfile.php/999/mod_resource/content/1/Slide%201.pdf"
            },
        )
        folder_html = f"""
        <section id="region-main">
          <div class="foldertree">
            <a href="https://{LMS_DOMAIN}/pluginfile.php/888/mod_folder/content/0/Contoh_CFG.pdf?forcedownload=1">Contoh_CFG.pdf</a>
            <a href="https://{LMS_DOMAIN}/pluginfile.php/888/mod_folder/content/0/Extra,Comma.pdf?forcedownload=1">Extra,Comma.pdf</a>
          </div>
        </section>
        """
        routes = {
            f"https://{LMS_DOMAIN}/course/view.php?id=101": FakeResponse(
                text=REMUI_COURSE_VIEW_HTML
            ),
            # Note: cmid=50301 (Section 0) is intentionally NOT routed to prove section_filter=1 skips probing Section 0!
            f"https://{LMS_DOMAIN}/mod/resource/view.php?id=50302&redirect=1": redirect_resp,
            f"https://{LMS_DOMAIN}/mod/folder/view.php?id=50303": FakeResponse(text=folder_html),
            f"https://{LMS_DOMAIN}/pluginfile.php/700001/course/section/6001/1.%20Pendahuluan_TBA.pdf": FakeResponse(
                content=b"%PDF-summary", headers={"Content-Type": "application/pdf"}
            ),
            f"https://{LMS_DOMAIN}/pluginfile.php/999/mod_resource/content/1/Slide%201.pdf": FakeResponse(
                content=b"%PDF-slide1", headers={"Content-Type": "application/pdf"}
            ),
            f"https://{LMS_DOMAIN}/pluginfile.php/888/mod_folder/content/0/Contoh_CFG.pdf?forcedownload=1": FakeResponse(
                content=b"%PDF-folder1", headers={"Content-Type": "application/pdf"}
            ),
            f"https://{LMS_DOMAIN}/pluginfile.php/888/mod_folder/content/0/Extra,Comma.pdf?forcedownload=1": FakeResponse(
                content=b"%PDF-comma", headers={"Content-Type": "application/pdf"}
            ),
        }
        client = FakeLMSClient(routes)

        # 1. List mode when neither --all nor --files is passed
        listed = download_course_files(client, 101, section_filter=1)
        self.assertEqual(listed["status"], "list")
        self.assertTrue(redirect_resp.closed)
        self.assertEqual(
            [f["name"] for f in listed["files"]],
            ["1. Pendahuluan_TBA.pdf", "Slide 1.pdf", "Contoh_CFG.pdf", "Extra,Comma.pdf"],
        )

        # 2. Download specific file by activity_name (case-insensitive) and comma filename
        with tempfile.TemporaryDirectory() as tmp:
            dl = download_course_files(
                client,
                101,
                section_filter=1,
                files=["slide pekan 1", "Extra,Comma.pdf"],
                out_dir=tmp,
            )
            self.assertEqual(dl["status"], "downloaded")
            self.assertEqual(dl["count"], 2)
            self.assertEqual((Path(tmp) / "Slide 1.pdf").read_bytes(), b"%PDF-slide1")
            self.assertEqual((Path(tmp) / "Extra,Comma.pdf").read_bytes(), b"%PDF-comma")

    def test_resource_html_wrapper_direct_binary_and_reject_html_on_download(self):
        view_html = """
        <section id="region-main">
          <li class="section main" data-for="section" data-id="50" data-number="2">
            <h3 class="sectionname">Week 2</h3>
            <ul data-for="cmlist">
              <li class="activity modtype_resource" data-for="cmitem" data-id="601">
                <div data-activityname="Embedded Handout">
                  <a class="aalink" href="/mod/resource/view.php?id=601">Embedded Handout</a>
                </div>
              </li>
              <li class="activity modtype_resource" data-for="cmitem" data-id="602">
                <div data-activityname="Direct Binary">
                  <a class="aalink" href="/mod/resource/view.php?id=602">Direct Binary</a>
                </div>
              </li>
            </ul>
          </li>
        </section>
        """
        wrapper_601 = f"""
        <section id="region-main">
          <div class="resourceworkaround">
            Click <a href="https://{LMS_DOMAIN}/pluginfile.php/77/mod_resource/content/1/Handout.pdf">Handout.pdf</a>
          </div>
        </section>
        """
        bin_probe_602 = FakeResponse(
            status_code=200,
            content=b"PK\x03\x04zipbytes",
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="DirectLab.zip"',
            },
        )
        routes = {
            f"https://{LMS_DOMAIN}/course/view.php?id=12": FakeResponse(text=view_html),
            f"https://{LMS_DOMAIN}/mod/resource/view.php?id=601&redirect=1": FakeResponse(
                status_code=200,
                text=wrapper_601,
                headers={"Content-Type": "text/html; charset=utf-8"},
            ),
            f"https://{LMS_DOMAIN}/mod/resource/view.php?id=602&redirect=1": bin_probe_602,
            # Return unexpected HTML when downloading Handout.pdf to verify rejection!
            f"https://{LMS_DOMAIN}/pluginfile.php/77/mod_resource/content/1/Handout.pdf": FakeResponse(
                status_code=200,
                text="<html><body>Error page</body></html>",
                headers={"Content-Type": "text/html"},
            ),
        }
        client = FakeLMSClient(routes)
        discovered = discover_course_files(client, 12)
        self.assertEqual([d["name"] for d in discovered], ["Handout.pdf", "DirectLab.zip"])
        self.assertTrue(bin_probe_602.closed)

        with tempfile.TemporaryDirectory() as tmp:
            result = download_course_files(client, 12, files=["Handout.pdf"], out_dir=tmp)
            self.assertEqual(result["status"], "failed")
            self.assertIn("text/html", result["errors"][0]["reason"])
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_course_errorbox_detection_when_sections_empty(self):
        err_html = """
        <section id="region-main">
          <div class="box errorbox alert alert-danger">
            Can not find data record in database table course.
          </div>
        </section>
        """
        with self.assertRaisesRegex(RuntimeError, "Can not find data record"):
            parse_course_sections_html(err_html, 99999)

        client = FakeLMSClient(
            {
                f"https://{LMS_DOMAIN}/course/view.php?id=99999": FakeResponse(text=err_html),
            }
        )
        with self.assertRaisesRegex(RuntimeError, "Can not find data record"):
            get_course_sections(client, 99999)

    def test_direct_section_by_id_and_sharepoint_module_download(self):
        lab_section_10_html = f"""
        <nav aria-label="Navigation bar"><ol class="breadcrumb">
          <li class="breadcrumb-item"><a href="https://{LMS_DOMAIN}/course/view.php?id=3" title="SISTEM OPERASI">PRAK-SO</a></li>
          <li class="breadcrumb-item"><span>General</span></li>
        </ol></nav>
        <section id="region-main">
          <div class="single-section"><ul class="topics">
            <li class="section course-section main" data-for="section" data-id="10" data-number="0">
              <div class="content">
                <ul class="section" data-for="cmlist">
                  <li class="activity label modtype_label" data-id="50202">
                    <div class="activity-item" data-activityname="LINK PENTING">
                      <div class="activity-altcontent">
                        <a href="https://telkomuniversityofficial-my.sharepoint.com/:b:/g/personal/examplelab/IQExample">
                          [S1 IF REG] MODUL PRAKTIKUM SISTEM OPERASI
                        </a>
                        <a href="https://telkomuniversityofficial-my.sharepoint.com/:f:/g/personal/examplelab/IgFolder">
                          XINU &amp; UBUNTU DOWNLOAD
                        </a>
                        <a href="https://lab.example.org">WEBSITE LAB</a>
                      </div>
                    </div>
                  </li>
                </ul>
              </div>
            </li>
          </ul></div>
        </section>
        """
        client = FakeLMSClient(
            {
                f"https://{LMS_DOMAIN}/course/section.php?id=10": FakeResponse(
                    text=lab_section_10_html
                ),
            }
        )

        sec_data = get_section_by_id(client, 10)
        self.assertEqual(sec_data["course_id"], 3)
        self.assertEqual(sec_data["sections"][0]["name"], "General")

        # SharePoint :b: file is discovered, while :f: folder and lab.example.org are excluded!
        files = discover_course_files(client, course_id=None, section_filter=10)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["source"], "sharepoint")
        self.assertEqual(files[0]["name"], "[S1 IF REG] MODUL PRAKTIKUM SISTEM OPERASI")

        def fake_sp_opener(url):
            return FakeResponse(
                status_code=200,
                url="https://telkomuniversityofficial-my.sharepoint.com/personal/examplelab/Documents/MODUL%20CONTOH.pdf?ga=1",
                content=b"%PDF-1.6 fake lab module",
                headers={"Content-Type": "application/pdf"},
            )

        with tempfile.TemporaryDirectory() as tmp:
            dl_res = download_course_files(
                client,
                course_id=None,
                section_filter=10,
                files=["[S1 IF REG] MODUL PRAKTIKUM SISTEM OPERASI"],
                out_dir=tmp,
                sharepoint_opener=fake_sp_opener,
            )
            self.assertEqual(dl_res["status"], "downloaded")
            saved = Path(dl_res["downloaded"][0])
            self.assertEqual(saved.name, "MODUL CONTOH.pdf")
            self.assertEqual(saved.read_bytes(), b"%PDF-1.6 fake lab module")
