"""
Auto-Apply Agent — uses YOUR real Chrome + Simplify extension via CDP.

How it works:
  1. Closes any running Chrome
  2. Relaunches Chrome with your real profile + remote debugging enabled
  3. Connects to it via Playwright CDP — so Simplify, saved passwords, cookies all work
  4. Navigates to each job apply URL
  5. Waits for Simplify to auto-fill the form
  6. Handles submit + next job loop

Run:
    python main.py auto-apply
"""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ── Config ────────────────────────────────────────────────────────────────────

CHROME_EXE        = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
# Separate data dir = its own Chrome PROCESS = can bind debug port while main Chrome runs
AUTOAPPLY_DIR     = os.path.expandvars(r"%LOCALAPPDATA%\GoogleAutoApply")
DEBUG_PORT        = 9222
STEP_DELAY        = 1.2
RESUME_PARSE_WAIT = 4   # seconds to let the site parse an uploaded resume
FIRST_RUN_FLAG    = Path(__file__).parent / ".autoapply_profile_ready"

PROFILE = {
    "first_name":   "Nandu",
    "last_name":    "Manikantan Nair Shaily",
    "full_name":    "Nandu Manikantan Nair Shaily",
    "email":        "n.nair456@gmail.com",
    "phone":        "(512) 815-2329",
    "phone_raw":    "5128152329",
    "address":      "123 abc street",
    "city":         "Austin",
    "state":        "TX",
    "zip":          "78727",
    "country":      "United States",
    "linkedin":     "https://www.linkedin.com/in/nandu-m-9827a9307",
    # Account password for ATS portals — set AUTOAPPLY_PASSWORD in .env.
    # Never hardcode it here: this file is committed to git.
    "password":     os.environ.get("AUTOAPPLY_PASSWORD", ""),
    "sponsorship":  "No",
    "work_auth":    "Yes",
    "gender":       "Male",
    "ethnicity":    "Asian",
    "veteran":      "No",
    "disability":   "No",
    "years_exp":    "5",
    "start_avail":  "2 weeks",
}

EDUCATION = [
    {
        "school":       "University of Central Missouri",
        "degree":       "Master of Science",
        "field":        "Computer Science",
        "start_month":  "January", "start_year": "2023",
        "end_month":    "May",     "end_year":   "2024",
    },
    {
        "school":       "Amrita University",   # type manually — not in Workday dropdown
        "degree":       "Bachelor of Science",
        "field":        "Computer Science",
        "start_month":  "June",  "start_year": "2016",
        "end_month":    "April", "end_year":   "2020",
    },
]


# ── Chrome launcher ───────────────────────────────────────────────────────────

def is_debug_port_open() -> bool:
    """Check if Chrome is already listening on the debug port."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", DEBUG_PORT), timeout=2):
            return True
    except OSError:
        return False


AUTOAPPLY_PROFILE = "AutoApply"   # Chrome profile name — separate from your Default
FIRST_RUN_FLAG    = Path(__file__).parent / ".autoapply_profile_ready"


def launch_chrome_with_debug():
    """
    Opens a dedicated 'AutoApply' Chrome profile alongside your existing Chrome.
    Uses pure Playwright form-filling — no extensions required.
    """
    if is_debug_port_open():
        print(f"✅ AutoApply Chrome already running — connecting.")
        return

    os.makedirs(AUTOAPPLY_DIR, exist_ok=True)
    cmd = [
        CHROME_EXE,
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={AUTOAPPLY_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
    ]
    subprocess.Popen(cmd)
    print("✅ AutoApply Chrome opened.")

    # Wait for Chrome debug port to be ready
    print("   Waiting for Chrome to be ready…", end="")
    for i in range(20):
        time.sleep(1)
        if is_debug_port_open():
            print(f" ready ({i+1}s)")
            return
        print(".", end="", flush=True)
    print("\n⚠ Port slow — trying to connect anyway")


# ── Site detector ─────────────────────────────────────────────────────────────

def detect_site(url: str) -> str:
    url = url.lower()
    if "myworkdayjobs.com" in url or "wd1.myworkday" in url or "wd5.myworkday" in url:
        return "workday"
    if "greenhouse.io" in url or "boards.greenhouse" in url:
        return "greenhouse"
    if "jobs.lever.co" in url:
        return "lever"
    if "ashbyhq.com" in url:
        return "ashby"
    if "amazon.jobs" in url:
        return "amazon"
    if "jobs.smartrecruiters.com" in url or "smartrecruiters.com" in url:
        return "smartrecruiters"
    return "generic"


# ── Main agent ────────────────────────────────────────────────────────────────

class AutoApplyAgent:

    def __init__(self, browser, pw):
        self._browser  = browser
        self._pw       = pw
        self.page      = None
        self.context   = None
        self._init_page()
        self.applied:  list[dict] = []
        self.skipped:  list[dict] = []
        self.failed:   list[dict] = []

    def _init_page(self):
        """Get a live page, reconnecting to Chrome if needed."""
        try:
            # Try existing context + page first
            if self._browser and self._browser.contexts:
                ctx = self._browser.contexts[0]
                # Filter to non-dead pages
                live = [p for p in ctx.pages if not self._is_dead(p)]
                if live:
                    self.context = ctx
                    self.page = live[0]
                    return
        except Exception:
            pass

        # Need a fresh page
        try:
            ctx = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
            self.context = ctx
            self.page = ctx.new_page()
        except Exception as e:
            print(f"  ⚠ Could not get page: {e}")

    def _is_dead(self, page) -> bool:
        try:
            _ = page.url
            return False
        except Exception:
            return True

    def _get_fresh_page(self):
        """Always returns a live page, creating one if needed."""
        if self.page and not self._is_dead(self.page):
            return self.page
        self._init_page()
        return self.page

    # ── Human pause ──────────────────────────────────────────────────────────

    def _ask(self, prompt: str, options: list[str] | None = None) -> str:
        print(f"\n{'─'*60}")
        print(f"⏸  PAUSE: {prompt}")
        if options:
            for i, o in enumerate(options, 1):
                print(f"   {i}. {o}")
            print("   (type a number or your own answer)")
        ans = input(">>> ").strip()
        if options and ans.isdigit():
            idx = int(ans) - 1
            if 0 <= idx < len(options):
                ans = options[idx]
        return ans

    # ── Low-level helpers ─────────────────────────────────────────────────────

    def _click(self, page, selector: str, timeout=4000) -> bool:
        try:
            el = page.wait_for_selector(selector, timeout=timeout, state="visible")
            if el:
                el.scroll_into_view_if_needed()
                time.sleep(0.4)
                el.click()
                time.sleep(STEP_DELAY)
                return True
        except Exception:
            pass
        return False

    def _fill(self, page, selector: str, value: str, timeout=4000) -> bool:
        try:
            el = page.wait_for_selector(selector, timeout=timeout, state="visible")
            if el:
                el.scroll_into_view_if_needed()
                el.click()
                time.sleep(0.5)
                # Check for dropdown after click
                time.sleep(0.4)
                el.fill(value)
                time.sleep(STEP_DELAY)
                return True
        except Exception:
            pass
        return False

    def _type_with_dropdown(self, page, selector: str, value: str, timeout=4000, press_enter_if_no_match=False) -> bool:
        """
        Click field, type slowly to trigger autocomplete, then:
        - If a dropdown appears: pick best match (or press Enter if no match, e.g. Amrita)
        - If no dropdown: press Tab to commit
        """
        try:
            el = page.wait_for_selector(selector, timeout=timeout, state="visible")
            if not el:
                return False
            el.scroll_into_view_if_needed()
            el.click()
            time.sleep(0.5)
            el.fill("")
            el.type(value, delay=80)
            time.sleep(1.5)

            # Look for dropdown options
            opts = page.query_selector_all(
                "[role='option'], [class*='suggestion'], [class*='autocomplete'] li, "
                "[data-automation-id='promptOption']"
            )
            if opts:
                val_lower = value.lower()
                best = None
                for o in opts:
                    txt = (o.inner_text() or "").strip().lower()
                    if val_lower[:6] in txt or txt[:6] in val_lower:
                        best = o
                        break
                if best:
                    best.click()
                    time.sleep(STEP_DELAY)
                    return True
                elif press_enter_if_no_match:
                    # e.g. Amrita University not in Workday list — press Enter
                    el.press("Enter")
                    time.sleep(STEP_DELAY)
                    return True
                else:
                    opts[0].click()
                    time.sleep(STEP_DELAY)
                    return True
            else:
                el.press("Tab")
                time.sleep(STEP_DELAY)
                return True
        except Exception:
            return False

    def _select_option(self, page, selector: str, value_fragment: str, timeout=3000) -> bool:
        """Fill a <select> dropdown by selecting the option containing value_fragment."""
        try:
            sel_el = page.wait_for_selector(selector, timeout=timeout, state="visible")
            if not sel_el:
                return False
            opts = sel_el.query_selector_all("option")
            frag = value_fragment.lower()
            for o in opts:
                txt = (o.inner_text() or "").lower()
                if frag in txt or txt in frag:
                    val = o.get_attribute("value")
                    sel_el.select_option(value=val)
                    time.sleep(STEP_DELAY)
                    return True
        except Exception:
            pass
        return False

    def _field_empty(self, page, selector: str) -> bool:
        try:
            el = page.query_selector(selector)
            if el:
                return len(el.input_value()) < 2
        except Exception:
            pass
        return True

    # ── Account creation ──────────────────────────────────────────────────────

    def _handle_account_creation(self, page):
        print("  🔐 Creating account…")
        self._fill(page, "input[type='email'], input[name*='email']", PROFILE["email"])
        # Password fields
        pw_inputs = page.query_selector_all("input[type='password']")
        for pw in pw_inputs:
            pw.fill(PROFILE["password"])
            time.sleep(STEP_DELAY)
        self._fill(page, "input[name*='first']", PROFILE["first_name"])
        self._fill(page, "input[name*='last']",  PROFILE["last_name"])
        # Submit
        for sel in ["button[type='submit']", "button:has-text('Create')",
                    "button:has-text('Sign up')", "button:has-text('Register')"]:
            if self._click(page, sel):
                page.wait_for_load_state("networkidle", timeout=8000)
                break

    # ── Common field fill (any site) ──────────────────────────────────────────

    def _fill_common(self, page):
        """Fill standard name/contact fields. Skip if already filled."""
        pairs = [
            (["input[data-automation-id*='firstName']", "input[name*='first_name']",
              "input[id*='firstName']", "input[placeholder*='First name']"], PROFILE["first_name"]),
            (["input[data-automation-id*='lastName']", "input[name*='last_name']",
              "input[id*='lastName']",  "input[placeholder*='Last name']"],  PROFILE["last_name"]),
            (["input[type='email']", "input[data-automation-id*='email']",
              "input[name*='email']", "input[placeholder*='Email']"],        PROFILE["email"]),
            (["input[type='tel']", "input[data-automation-id*='phone']",
              "input[name*='phone']", "input[placeholder*='Phone']"],        PROFILE["phone"]),
            (["input[data-automation-id*='addressLine1']", "input[name*='address']",
              "input[placeholder*='Address']", "input[placeholder*='Street']"], PROFILE["address"]),
            (["input[data-automation-id*='city']", "input[name*='city']",
              "input[placeholder*='City']"], PROFILE["city"]),
            (["input[data-automation-id*='postalCode']", "input[name*='zip']",
              "input[name*='postal']", "input[placeholder*='Zip']"], PROFILE["zip"]),
        ]
        for selectors, value in pairs:
            for sel in selectors:
                try:
                    el = page.query_selector(sel)
                    if el and el.is_visible():
                        existing = el.input_value()
                        if len(existing) > 2:
                            break
                        el.click()
                        time.sleep(0.5)
                        el.fill(value)
                        time.sleep(STEP_DELAY)
                        break
                except Exception:
                    pass

    # ── Demographic / EEO ─────────────────────────────────────────────────────

    def _fill_demographics(self, page):
        """Fill gender, ethnicity, veteran, disability, sponsorship fields."""
        try:
            labels = page.query_selector_all("label")
            for lbl in labels:
                text = (lbl.inner_text() or "").lower()
                if any(p in text for p in ["authorized to work", "legally authorized", "eligible to work"]):
                    self._click_radio_near(page, lbl, "yes")
                elif any(p in text for p in ["require sponsorship", "need sponsorship", "visa sponsor"]):
                    self._click_radio_near(page, lbl, "no")
                elif any(p in text for p in ["veteran", "military"]):
                    self._click_radio_near(page, lbl, "no")
                elif "disability" in text:
                    self._click_radio_near(page, lbl, "no")

            # Gender / ethnicity <select> dropdowns
            for sel in page.query_selector_all("select"):
                name = (sel.get_attribute("name") or sel.get_attribute("id") or "").lower()
                if "gender" in name:
                    self._select_option(page, f"#{sel.get_attribute('id')}", PROFILE["gender"]) if sel.get_attribute("id") else None
                elif any(k in name for k in ["race", "ethnic"]):
                    self._select_option(page, f"#{sel.get_attribute('id')}", PROFILE["ethnicity"]) if sel.get_attribute("id") else None
        except Exception:
            pass

    def _click_radio_near(self, page, label_el, answer: str):
        try:
            # Get parent container
            container = label_el.evaluate_handle(
                "el => el.closest('fieldset') || el.closest('[role=\"group\"]') || el.parentElement"
            )
            radios = container.query_selector_all("input[type='radio']")
            for r in radios:
                val = (r.get_attribute("value") or "").lower()
                # Also get the text of the label associated with this radio
                rid = r.get_attribute("id")
                label_text = ""
                if rid:
                    lbl = page.query_selector(f"label[for='{rid}']")
                    label_text = (lbl.inner_text() or "").lower() if lbl else ""
                if answer in val or answer in label_text:
                    if not r.is_checked():
                        r.click()
                        time.sleep(STEP_DELAY)
                    return
        except Exception:
            pass

    # ── Education (Workday-specific) ──────────────────────────────────────────

    def _fill_education(self, page):
        try:
            for i, edu in enumerate(EDUCATION):
                print(f"  📚 Education {i+1}: {edu['school']}")
                if i > 0:
                    for s in ["button:has-text('Add Another')", "button:has-text('Add Education')"]:
                        if self._click(page, s, timeout=2000):
                            break
                    time.sleep(1)

                # School name — type + dropdown (Amrita: press Enter if not found)
                for sel in ["input[data-automation-id*='school']",
                             "input[placeholder*='School']", "input[placeholder*='Institution']"]:
                    if self._type_with_dropdown(page, sel, edu["school"],
                                                press_enter_if_no_match="amrita" in edu["school"].lower()):
                        break

                # Degree
                for sel in ["select[data-automation-id*='degree']", "select[id*='degree']"]:
                    if self._select_option(page, sel, edu["degree"]):
                        break
                for sel in ["input[placeholder*='Degree']", "input[data-automation-id*='degree']"]:
                    if self._fill(page, sel, edu["degree"]):
                        break

                # Field of study
                for sel in ["input[placeholder*='Field']", "input[placeholder*='Major']",
                             "input[data-automation-id*='field']"]:
                    if self._fill(page, sel, edu["field"]):
                        break

                # Start date
                for sel in ["input[data-automation-id*='startDate']", "input[placeholder*='Start']"]:
                    if self._fill(page, sel, f"{edu['start_month']} {edu['start_year']}"):
                        break
                # Try year dropdowns
                for sel in ["select[data-automation-id*='startYear']", "select[id*='startYear']"]:
                    self._select_option(page, sel, edu["start_year"])

                # End date
                for sel in ["input[data-automation-id*='endDate']", "input[placeholder*='End']"]:
                    if self._fill(page, sel, f"{edu['end_month']} {edu['end_year']}"):
                        break
                for sel in ["select[data-automation-id*='endYear']", "select[id*='endYear']"]:
                    self._select_option(page, sel, edu["end_year"])

        except Exception as e:
            print(f"  ⚠ Education error: {e}")

    # ── Essay auto-generate ───────────────────────────────────────────────────

    def _gen_essay(self, question: str, job: dict) -> str:
        q = question.lower()
        title   = job.get("title",   "this role")
        company = job.get("company", "your company")
        skills  = "Java, Spring Boot, React, AWS, and LangChain"

        if any(k in q for k in ["why", "interest", "excited", "passionate", "motivation"]):
            return (f"I'm excited about the {title} opportunity at {company} because it aligns with my 5+ years "
                    f"of experience building scalable, AI-powered systems using {skills}. "
                    f"I'm particularly drawn to {company}'s engineering culture and the opportunity to "
                    f"deliver high-impact products at scale.")
        if any(k in q for k in ["yourself", "background", "introduce", "tell us"]):
            return (f"I'm a Full Stack Software Engineer with 5+ years of experience at Amazon and Cognizant, "
                    f"specializing in {skills}. I've built LLM-driven applications, microservices on Kubernetes, "
                    f"and React dashboards serving thousands of users. I'm passionate about building reliable, "
                    f"scalable systems and thrive in fast-paced engineering environments.")
        if any(k in q for k in ["strength", "best quality"]):
            return ("My greatest strength is bridging backend depth with full-stack breadth — I can architect "
                    "a distributed system, implement a React UI, and deploy it on AWS, all while keeping "
                    "maintainability and performance front and center.")
        if any(k in q for k in ["weakness", "improve"]):
            return ("I sometimes over-engineer solutions before validating assumptions. I've learned to timebox "
                    "design decisions and ship iteratively, letting real-world feedback guide refinement.")
        return (f"I bring 5+ years of full-stack engineering experience with a strong track record in {skills}. "
                f"I'm confident the {title} role at {company} is a great fit for my skills and career goals.")

    def _handle_essays(self, page, job: dict):
        try:
            textareas = page.query_selector_all("textarea")
            for ta in textareas:
                if not ta.is_visible():
                    continue
                existing = ta.input_value()
                if existing and len(existing) > 20:
                    continue
                label_text = "Tell us about yourself"
                ta_id = ta.get_attribute("id")
                if ta_id:
                    lbl = page.query_selector(f"label[for='{ta_id}']")
                    if lbl:
                        label_text = lbl.inner_text()

                draft = self._gen_essay(label_text, job)
                print(f"\n  📝 Essay: {label_text[:60]}")
                print(f"     Draft: {draft[:120]}…")
                ans = self._ask("Press Enter to use this draft, or type a replacement:")
                final = ans if ans else draft
                ta.click()
                time.sleep(0.5)
                ta.fill(final)
                time.sleep(STEP_DELAY)
        except Exception as e:
            print(f"  ⚠ Essay error: {e}")

    def _handle_salary(self, page, job: dict):
        try:
            for sel in ["input[name*='salary']", "input[id*='salary']",
                        "input[placeholder*='salary']", "input[placeholder*='Salary']",
                        "input[name*='compensation']"]:
                el = page.query_selector(sel)
                if el and el.is_visible() and len(el.input_value()) < 2:
                    val = self._ask(f"Salary field — {job['title']} @ {job['company']} — what to enter? (or 'skip')")
                    if val.lower() not in ("skip", ""):
                        el.fill(val)
                        time.sleep(STEP_DELAY)
        except Exception:
            pass

    # ── Resume upload ─────────────────────────────────────────────────────────

    def _upload_resume(self, page, job: dict) -> bool:
        try:
            from resume_matcher import best_resume, load_resumes
            resumes = load_resumes()
            if not resumes:
                return False
            best = best_resume(job, resumes)
            if not best:
                return False
            name, score = best
            resume_path = Path(__file__).parent / "resumes" / name
            if not resume_path.exists():
                return False

            fi = page.query_selector("input[type='file']")
            if fi:
                fi.set_input_files(str(resume_path))
                print(f"  📎 Uploaded: {name} ({int(score*100)}% match)")
                time.sleep(RESUME_PARSE_WAIT)  # let the site parse the uploaded file
                return True
        except Exception as e:
            print(f"  ⚠ Resume upload error: {e}")
        return False

    # ── Workday ───────────────────────────────────────────────────────────────

    def _click_apply_button(self, page) -> bool:
        """Find and click the main Apply button on a job listing page."""
        # Try text-based button matches first (most reliable)
        for selector in [
            "a:has-text('Apply Now')",
            "button:has-text('Apply Now')",
            "a:has-text('Apply Manually')",
            "button:has-text('Apply Manually')",
            "a:has-text('Apply with Resume')",
            "button:has-text('Apply with Resume')",
            "a[data-automation-id='applyBtn']",
            "button[data-automation-id='applyBtn']",
            # SmartRecruiters
            "button:has-text('I\\'m interested')",
            "a:has-text('I\\'m interested')",
            "button:has-text('Apply')",
            "a:has-text('Apply')",
        ]:
            try:
                el = page.wait_for_selector(selector, timeout=3000, state="visible")
                if el:
                    text = el.inner_text().strip()
                    print(f"  → Clicking: '{text}'")
                    el.scroll_into_view_if_needed()
                    time.sleep(0.5)
                    el.click()
                    time.sleep(2)
                    return True
            except Exception:
                pass
        return False

    def _is_confirmation_page(self, page) -> bool:
        """Detect if we're on a submission confirmation page."""
        try:
            text = page.inner_text("body").lower()[:2000]
            return any(kw in text for kw in [
                "application submitted", "application received",
                "thank you for applying", "thanks for applying",
                "successfully submitted", "you have applied",
                "your application has been", "we received your application",
                "application complete", "submission complete",
            ])
        except Exception:
            return False

    def _apply_workday(self, page, job: dict):
        print("  🔵 Workday flow")

        # Step 1: Click the Apply button on the job listing page
        clicked = self._click_apply_button(page)
        if not clicked:
            print("  ⚠ No Apply button found — checking if already on form…")

        page.wait_for_load_state("networkidle", timeout=12000)

        # Account creation / login
        content = page.content().lower()
        if "create account" in content or "sign in" in content:
            # Prefer Create Account over Sign In
            if not self._click(page, "a:has-text('Create Account')", timeout=3000):
                self._click(page, "button:has-text('Create Account')", timeout=3000)
            time.sleep(1)
            self._handle_account_creation(page)
            page.wait_for_load_state("networkidle", timeout=10000)

        # Upload resume (triggers Workday parse + Simplify autofill)
        self._upload_resume(page, job)

        # Multi-section navigation loop
        for attempt in range(30):
            page.wait_for_load_state("networkidle", timeout=8000)
            body = page.inner_text("body").lower()[:3000]

            # Captcha?
            if any(k in body for k in ["captcha", "are you human", "not a robot"]):
                self._ask("⚠ CAPTCHA detected — please solve it in the browser, then press Enter.")

            # Fill all standard fields
            self._fill_common(page)
            self._fill_demographics(page)
            self._handle_essays(page, job)
            self._handle_salary(page, job)

            # Education section
            if any(k in body for k in ["education", "school", "university", "degree"]):
                self._fill_education(page)

            # Try Next / Save and Continue / Continue
            advanced = False
            for btn in ["Save and Continue", "Next", "Continue"]:
                if self._click(page, f"button:has-text('{btn}')", timeout=3000):
                    print(f"  → {btn}")
                    advanced = True
                    break

            # Check for confirmation page at any point
            if self._is_confirmation_page(page):
                print("  ✅ Application confirmed — moving to next job!")
                time.sleep(2)
                return True

            if not advanced:
                # Try Review → Submit sequence
                if self._click(page, "button:has-text('Review')", timeout=3000):
                    time.sleep(2)
                    page.wait_for_load_state("networkidle", timeout=8000)

                if self._click(page, "button:has-text('Submit')", timeout=4000):
                    print("  ⏳ Submitted — waiting for confirmation…")
                    time.sleep(3)
                    try:
                        page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:
                        pass
                    if self._is_confirmation_page(page):
                        print("  ✅ Confirmed!")
                        return True

                # Nothing left to click — ask user
                break

        # Already submitted? Check one more time
        if self._is_confirmation_page(page):
            print("  ✅ Confirmed!")
            return True

        ans = self._ask(
            "Workday: not sure what's on screen. What should I do?",
            ["I already submitted — move to next job",
             "Skip this job",
             "Stop the session"]
        )
        if "stop" in ans.lower():
            raise KeyboardInterrupt
        return "skip" not in ans.lower()

    # ── Greenhouse ────────────────────────────────────────────────────────────

    def _apply_greenhouse(self, page, job: dict):
        print("  🌿 Greenhouse flow")
        page.wait_for_load_state("networkidle", timeout=8000)
        self._click_apply_button(page)
        time.sleep(2)
        self._upload_resume(page, job)
        self._fill_common(page)
        self._handle_essays(page, job)
        self._handle_salary(page, job)
        self._fill_demographics(page)
        if self._click(page, "input[type='submit'], button[type='submit']"):
            time.sleep(3)
            if self._is_confirmation_page(page):
                print("  ✅ Greenhouse submitted!")
                return True
        if self._is_confirmation_page(page):
            print("  ✅ Greenhouse submitted!")
            return True
        ans = self._ask("Can't find submit — did you submit it? (Enter=yes / 'skip')")
        return "skip" not in ans.lower()

    # ── Lever ─────────────────────────────────────────────────────────────────

    def _apply_lever(self, page, job: dict):
        print("  ⚙ Lever flow")
        page.wait_for_load_state("networkidle", timeout=8000)
        self._fill(page, "input#name",  PROFILE["full_name"])
        self._fill(page, "input#email", PROFILE["email"])
        self._fill(page, "input#phone", PROFILE["phone"])
        self._upload_resume(page, job)
        self._handle_essays(page, job)
        self._handle_salary(page, job)
        if self._click(page, "button:has-text('Submit application'), button[type='submit']"):
            print("  ✅ Lever submitted!")
            time.sleep(3)
            return True
        ans = self._ask("Can't find submit — did you submit it? (Enter=yes / 'skip')")
        return "skip" not in ans.lower()

    # ── SmartRecruiters ───────────────────────────────────────────────────────

    def _apply_smartrecruiters(self, page, job: dict):
        print("  🟠 SmartRecruiters flow")
        page.wait_for_load_state("networkidle", timeout=10000)

        # Click "I'm interested" / "Apply Now"
        if not self._click_apply_button(page):
            print("  ⚠ No apply button found — may already be on form")
        time.sleep(2)
        page.wait_for_load_state("networkidle", timeout=8000)

        # SR shows a sign-in/create-account modal — prefer "Continue as guest" or create account
        for sel in [
            "button:has-text('Continue as guest')",
            "a:has-text('Continue as guest')",
            "button:has-text('Apply without account')",
        ]:
            if self._click(page, sel, timeout=3000):
                print("  → Continuing as guest")
                time.sleep(1)
                page.wait_for_load_state("networkidle", timeout=8000)
                break
        else:
            # No guest option — sign in or create account with email
            content = page.content().lower()
            if "create" in content or "sign" in content or "log in" in content:
                self._handle_account_creation(page)
                page.wait_for_load_state("networkidle", timeout=8000)

        self._upload_resume(page, job)
        self._fill_common(page)
        self._handle_essays(page, job)
        self._handle_salary(page, job)
        self._fill_demographics(page)

        # SR multi-step: click Next / Continue until Submit
        for _ in range(15):
            page.wait_for_load_state("networkidle", timeout=6000)
            if self._is_confirmation_page(page):
                print("  ✅ SmartRecruiters submitted!")
                return True
            self._fill_common(page)
            self._handle_essays(page, job)
            advanced = False
            for btn in ["Next", "Continue", "Save and continue"]:
                if self._click(page, f"button:has-text('{btn}')", timeout=3000):
                    print(f"  → {btn}")
                    advanced = True
                    break
            if not advanced:
                if self._click(page, "button:has-text('Submit')", timeout=4000):
                    time.sleep(3)
                    if self._is_confirmation_page(page):
                        print("  ✅ SmartRecruiters submitted!")
                        return True
                break

        if self._is_confirmation_page(page):
            print("  ✅ SmartRecruiters submitted!")
            return True

        ans = self._ask(
            "SmartRecruiters: form needs attention or already submitted?",
            ["I submitted it — mark done", "Skip this job", "Stop session"],
        )
        if "stop" in ans.lower(): raise KeyboardInterrupt
        return "skip" not in ans.lower()

    # ── Generic ───────────────────────────────────────────────────────────────

    def _apply_generic(self, page, job: dict):
        print("  🌐 Generic flow")
        page.wait_for_load_state("networkidle", timeout=10000)

        # Click apply button if on a job listing page (not yet on form)
        self._click_apply_button(page)
        time.sleep(2)

        # Account creation if prompted
        content = page.content().lower()
        if any(k in content for k in ["create account", "sign up", "register"]):
            self._handle_account_creation(page)
            page.wait_for_load_state("networkidle", timeout=8000)

        self._upload_resume(page, job)
        self._fill_common(page)
        self._handle_essays(page, job)
        self._handle_salary(page, job)
        self._fill_demographics(page)

        # Try various submit buttons
        for sel in ["button:has-text('Apply Now')", "button:has-text('Submit Application')",
                    "button:has-text('Submit')", "input[type='submit']",
                    "button[type='submit']"]:
            if self._click(page, sel):
                print("  ✅ Generic submitted!")
                time.sleep(3)
                return True

        ans = self._ask(
            "Can't find a submit button or the form needs attention.",
            ["I'll fill/submit it manually — press Enter when done",
             "Skip this job",
             "Stop session"]
        )
        if "stop" in ans.lower():
            raise KeyboardInterrupt
        return "skip" not in ans.lower()

    # ── Apply one job ─────────────────────────────────────────────────────────

    def apply_one(self, job: dict) -> bool:
        url   = job.get("apply_url", "")
        title = job.get("title",     "Unknown")
        co    = job.get("company",   "Unknown")

        print(f"\n{'━'*60}")
        print(f"🚀  {title}  @  {co}")
        print(f"    {url}")

        if not url:
            print("  ⚠ No URL — skipping")
            return False

        site = detect_site(url)
        print(f"  Site: {site}")

        # Pick resume now so we know which file to upload
        try:
            from resume_matcher import best_resume, load_resumes
            resumes = load_resumes()
            best = best_resume(job, resumes)
            if best:
                print(f"  Resume: {best[0]} ({int(best[1]*100)}% match)")
        except Exception:
            pass

        # Get a guaranteed-live page before each job
        working_page = self._get_fresh_page()
        if not working_page:
            print("  ❌ Could not get a live browser page — stopping.")
            raise KeyboardInterrupt

        pages_before = len([p for p in self.context.pages if not self._is_dead(p)])

        try:
            working_page.goto(url, timeout=20000, wait_until="domcontentloaded")
        except Exception as e:
            err = str(e)
            if "interrupted" in err.lower():
                print(f"  ↪ Redirected mid-navigation — waiting for page to settle…")
                time.sleep(3)
            elif "closed" in err.lower():
                # Page was closed by Chrome redirect — get a new one and retry
                print(f"  ↪ Page closed by browser — opening new tab…")
                self._init_page()
                working_page = self.page
                if not working_page:
                    print("  ❌ Could not recover page — skipping job")
                    return False
                try:
                    working_page.goto(url, timeout=20000, wait_until="domcontentloaded")
                except Exception as e2:
                    print(f"  ❌ Retry failed: {e2}")
                    return False
            else:
                print(f"  ⚠ Navigation error: {e}")
                ans = self._ask("Navigation failed — skip?", ["Yes skip", "No I'll handle it"])
                if "yes" in ans.lower():
                    return False

        # Figure out which tab to use — prefer newly opened tab (job site)
        live_pages = [p for p in self.context.pages if not self._is_dead(p)]
        active = live_pages[-1] if live_pages else working_page
        try:
            active.bring_to_front()
        except Exception:
            pass

        self.page = active  # update reference

        # Let page fully load
        try:
            active.wait_for_load_state("load", timeout=10000)
        except Exception:
            pass
        time.sleep(2)

        try:
            print(f"  📍 {active.url[:80]}")
        except Exception:
            pass

        # ── Dead link / expired job check — skip immediately ──────────────
        try:
            body = active.inner_text("body").lower()[:500]
            dead_phrases = [
                "page not found", "job not found", "job is no longer",
                "no longer available", "position has been filled",
                "this job has expired", "404", "error 404",
                "doesn't exist", "does not exist", "not available",
                "posting is closed", "job posting closed",
            ]
            if any(p in body for p in dead_phrases):
                print("  ⏭ Job expired / page not found — skipping")
                return False
        except Exception:
            pass
        # ─────────────────────────────────────────────────────────────────

        success = False
        try:
            if site == "workday":
                success = self._apply_workday(active, job)
            elif site == "greenhouse":
                success = self._apply_greenhouse(active, job)
            elif site == "lever":
                success = self._apply_lever(active, job)
            elif site == "smartrecruiters":
                success = self._apply_smartrecruiters(active, job)
            else:
                success = self._apply_generic(active, job)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"  ❌ Error: {e}")
            ans = self._ask(f"Error: {e}", ["Skip", "I'll handle it", "Stop"])
            if "stop" in ans.lower():
                raise KeyboardInterrupt
            success = "handle" in ans.lower()

        # Close extra tabs
        for p in self.context.pages[1:]:
            try:
                p.close()
            except Exception:
                pass

        # Mark in DB
        if success:
            try:
                from tracker import set_status
                set_status(job["id"], "applied")
                print("  ✅ Marked applied in DB")
            except Exception:
                pass

        return success

    # ── Main loop ─────────────────────────────────────────────────────────────

    def run(self, jobs: list[dict]):
        print(f"\n🤖 Starting auto-apply — {len(jobs)} jobs")

        # Sort by resume match
        try:
            from resume_matcher import best_resume, load_resumes
            resumes = load_resumes()
            if resumes:
                scored = sorted(jobs, key=lambda j: (best_resume(j, resumes) or (None, 0))[1], reverse=True)
                jobs = scored
                print(f"  Sorted by best resume match")
        except Exception:
            pass

        for i, job in enumerate(jobs, 1):
            print(f"\n[{i}/{len(jobs)}] ", end="")
            try:
                ok = self.apply_one(job)
                (self.applied if ok else self.skipped).append(job)
            except KeyboardInterrupt:
                print("\n\n⛔ Stopped by user.")
                break
            except Exception as e:
                print(f"  ❌ Unexpected: {e}")
                self.failed.append(job)
            time.sleep(1.5)

        print(f"\n{'━'*60}")
        print(f"📊  Applied: {len(self.applied)}  |  Skipped: {len(self.skipped)}  |  Failed: {len(self.failed)}")
        if self.applied:
            print("✅ Applied to:")
            for j in self.applied:
                print(f"   • {j['title']} @ {j['company']}")


# ── Entry point ───────────────────────────────────────────────────────────────

def run_auto_apply(status_filter: str = "saved", source_filter: str | None = None):
    from tracker import get_all_jobs, init_db
    from playwright.sync_api import sync_playwright

    init_db()
    jobs = [j for j in get_all_jobs()
            if j.get("status") in ("saved",) or status_filter == "all"]
    if source_filter:
        jobs = [j for j in jobs if j.get("source", "").lower() == source_filter.lower()]

    if not jobs:
        print("No jobs to apply to. Fetch some first.")
        return

    print(f"Found {len(jobs)} jobs.")

    # Launch Chrome with debug port
    launch_chrome_with_debug()

    with sync_playwright() as pw:
        browser = None
        # Retry connection — Chrome needs a moment to fully bind the port
        for attempt in range(12):
            try:
                browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{DEBUG_PORT}")
                print(f"✅ Connected to Chrome (attempt {attempt+1})")
                break
            except Exception as e:
                if attempt < 11:
                    print(f"  Waiting for Chrome… ({attempt+1}/12)")
                    time.sleep(2)
                else:
                    print(f"❌ Could not connect to Chrome: {e}")
                    print("\nFix: Open Chrome manually, then in the address bar run:")
                    print(f'  chrome.exe --remote-debugging-port={DEBUG_PORT}')
                    return

        if not browser:
            return

        print("\n✅ Chrome ready — starting auto-apply loop…\n")

        agent = AutoApplyAgent(browser, pw)
        try:
            agent.run(jobs)
        finally:
            print("\nBrowser left open so you can review. Close it manually when done.")


def apply_one_by_id(job_id: str):
    """Apply to a single job by its DB id. Called from the dashboard terminal launcher."""
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    from tracker import get_all_jobs, init_db
    from playwright.sync_api import sync_playwright

    init_db()
    jobs = get_all_jobs()
    job = next((j for j in jobs if j.get("id") == job_id), None)
    if not job:
        print(f"❌ Job id {job_id!r} not found in DB.")
        input("\nPress Enter to close…")
        return

    print(f"\n{'━'*60}")
    print(f"🎯  {job['title']}  @  {job['company']}")
    print(f"    {job.get('apply_url','')}")
    print(f"{'━'*60}\n")

    launch_chrome_with_debug()

    with sync_playwright() as pw:
        browser = None
        for attempt in range(12):
            try:
                browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{DEBUG_PORT}")
                print(f"✅ Connected to Chrome (attempt {attempt+1})")
                break
            except Exception as e:
                if attempt < 11:
                    print(f"  Waiting for Chrome… ({attempt+1}/12)")
                    time.sleep(2)
                else:
                    print(f"❌ Could not connect to Chrome: {e}")
                    input("\nPress Enter to close…")
                    return

        if not browser:
            return

        agent = AutoApplyAgent(browser, pw)
        try:
            ok = agent.apply_one(job)
            print(f"\n{'✅ Done!' if ok else '⏭ Skipped.'}")
        except KeyboardInterrupt:
            print("\n⛔ Stopped by user.")
        except Exception as e:
            print(f"\n❌ Error: {e}")
        finally:
            print("\nBrowser left open — close it manually when done.")
            input("Press Enter to close this window…")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Auto-apply agent")
    parser.add_argument("--job-id", help="Apply to a single job by its DB id (launched from dashboard)")
    args = parser.parse_args()

    if args.job_id:
        apply_one_by_id(args.job_id)
    else:
        run_auto_apply()
