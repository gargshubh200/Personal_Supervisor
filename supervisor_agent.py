import os
import re
import contextvars
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv
from langfuse import observe

from config_loader import (
    get_mcp_toggles,
    get_master_search_queries,
    get_master_locations,
    get_career_strategy_constraints,
    get_candidate_eligibility,
    get_india_location_keywords,
)

from JobSearchMCP.ats_direct_mcp import fetch_ats_direct_jobs
from JobSearchMCP.ats_google_dork_mcp import search_ats_via_google_dork
from JobSearchMCP.linkedin_job_scraper_mcp import fetch_linkedin_jobs
from JobSearchMCP.linkedin_hiring_posts_mcp import search_hiring_manager_posts
from JobSearchMCP.indeed_scraper_mcp import fetch_indeed_jobs
from JobSearchMCP.wellfound_scraper_mcp import fetch_wellfound_jobs
from JobSearchMCP.glassdoor_scraper_mcp import fetch_glassdoor_jobs
from JobSearchMCP.ambitionbox_scraper_mcp import fetch_ambitionbox_jobs

from SubAgents.hiring_manager_dm_agent import generate_hiring_manager_dm
from SubAgents.jd_analysis_agent import analyze_job_description
from SubAgents.matching_agent import evaluate_candidate_match
from SubAgents.application_strategy_agent import determine_application_strategy
from SubAgents.resume_tailoring_agent import run_resume_tailoring_workflow
from SubAgents.cover_letter_agent import run_cover_letter_workflow

from OtherMCP.personal_ops_mcp import generate_daily_standup_report
from OtherMCP.ground_truth_mcp import _load_profile
from OtherMCP.eligibility_mcp import check_candidate_eligibility
from OtherMCP.dispatch_mcp import generate_tailored_resume_docx, generate_cover_letter_docx
from OtherMCP.job_liveness import check_job_url, check_job_urls

from SubAgents.master_profile_agent import generate_master_profile, find_latest_resume_in_candidate_folder

from db_manager import DatabaseManager
from OtherMCP.notification_mcp import send_executive_briefing

load_dotenv()

# All toggles, search terms, locations, and career strategy constraints now
# live in config.yaml (repo root) — edit that file to tune behavior without
# touching this code. See config_loader.py for the loading/caching logic.
MCP_TOGGLES = get_mcp_toggles()
MASTER_SEARCH_QUERIES = get_master_search_queries()
MASTER_LOCATIONS = get_master_locations()
CAREER_STRATEGY_CONSTRAINTS = get_career_strategy_constraints()


INDIA_LOCATION_KEYWORDS = [k.lower() for k in get_india_location_keywords()]
CANDIDATE_ELIGIBILITY = get_candidate_eligibility()
INDIA_ELIGIBLE_REGION_REGEX = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in CANDIDATE_ELIGIBILITY["india_eligible_region_keywords"]) + r")\b", re.IGNORECASE
)
NON_INDIA_LOCATION_REGEX = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in CANDIDATE_ELIGIBILITY["non_india_location_keywords"]) + r")\b", re.IGNORECASE
)


def is_location_eligible(job_location: str, allowed_locations: list) -> bool:
    """
    Cheap pre-filter on the source-listed location, before any LLM call. Only
    rejects listings that explicitly name a non-India country/region and no
    India signal (e.g. "Remote - US", "Remote Canada", "Tokyo, Japan").
    Everything else — bare "Remote", "Unknown", or an unrecognized city — is
    deferred to the JD-analysis eligibility gate, which reads the JD's own
    location terms: ATS APIs often list only the HQ city (e.g. DeepIntent
    lists "New York" while its JD explicitly hires in India).
    """
    if not job_location or job_location.strip().upper() in ("N/A", "UNKNOWN"):
        return True
    loc_lower = job_location.lower()
    named_targets = [t.lower() for t in allowed_locations if t.lower() != "remote"]
    if any(t in loc_lower for t in named_targets + INDIA_LOCATION_KEYWORDS) or INDIA_ELIGIBLE_REGION_REGEX.search(loc_lower):
        return True
    return not NON_INDIA_LOCATION_REGEX.search(loc_lower)


def _job_source_fetchers() -> list:
    """(toggle_name, zero-arg fetcher) pairs for every STEP 2 job source."""
    return [
        ("ats_direct", lambda: fetch_ats_direct_jobs(per_company_limit=3)),
        ("ats_google_dork", lambda: search_ats_via_google_dork(limit=20)),
        ("linkedin_jobs", lambda: fetch_linkedin_jobs(search_queries=MASTER_SEARCH_QUERIES, locations=MASTER_LOCATIONS, limit_per_query=10)),
        ("indeed", lambda: fetch_indeed_jobs(search_queries=MASTER_SEARCH_QUERIES, locations=MASTER_LOCATIONS, limit=10)),
        ("wellfound", lambda: fetch_wellfound_jobs(search_queries=MASTER_SEARCH_QUERIES, locations=MASTER_LOCATIONS, limit=10)),
        ("glassdoor", lambda: fetch_glassdoor_jobs(search_queries=MASTER_SEARCH_QUERIES, locations=MASTER_LOCATIONS, limit=10)),
        ("ambitionbox", lambda: fetch_ambitionbox_jobs(search_queries=MASTER_SEARCH_QUERIES, locations=MASTER_LOCATIONS, limit=5)),
    ]


def _collect_raw_jobs() -> list:
    """Fetches from every enabled job source concurrently; one source failing doesn't block the others."""
    enabled = [(name, fetch) for name, fetch in _job_source_fetchers() if MCP_TOGGLES.get(name)]
    raw_jobs = []
    if not enabled:
        return raw_jobs

    with ThreadPoolExecutor(max_workers=len(enabled)) as executor:
        # Each task gets its own copy of the current context so Langfuse spans
        # stay nested under the supervisor trace instead of becoming orphan traces.
        futures = {
            executor.submit(contextvars.copy_context().run, fetch): name
            for name, fetch in enabled
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                jobs = future.result() or []
                print(f"📥 Source '{name}' returned {len(jobs)} jobs.")
                raw_jobs.extend(jobs)
            except Exception as e:
                print(f"⚠️ Source '{name}' failed: {str(e)}")
    return raw_jobs


def _process_single_job(job: dict, db: DatabaseManager, generate_cover_letters: bool) -> None:
    """Runs JD analysis -> matching -> strategy -> tailoring -> persistence for one job."""
    company = job['company']
    role = job['role']
    location = job.get('location', 'India')
    job_url = job.get('url', '') or job.get('job_url', '')

    current_lifecycle_status = "DISCOVERED"

    # 0. Liveness gate. ~27% of emailed jobs were later marked DELETED by the user (posting gone),
    # so don't spend LLM / tailoring / Drive work on a dead URL. Only definitive evidence (404/410,
    # Greenhouse ?error=true, empty Oracle requisition...) counts; UNKNOWN proceeds as normal.
    liveness = check_job_url(job_url)
    if liveness.status == "DEAD":
        print(f"🪦 [Liveness Gate] DELETED {company} - {role}: {liveness.reason}")
        db.save_application_record(
            company=company,
            title=role,
            location=location,
            match_score=0,
            core_capability_score=0,
            strategy="LOW",
            decision="SKIP",
            status="DELETED",
            dealbreaker_triggered=True,
            dealbreaker_reason=f"Job URL is dead: {liveness.reason}",
            job_url=job_url
        )
        return

    # 1. Parse Job Description (incl. experience / employment type / location eligibility facts)
    jd_analysis = analyze_job_description(job["jd_text"], listed_location=location)

    # 1b. Deterministic Eligibility Gate — hard constraints from config.yaml,
    # checked before spending matching / strategy / tailoring LLM calls.
    eligibility = check_candidate_eligibility(jd_analysis, listed_location=location)
    if not eligibility["eligible"]:
        reason = " | ".join(eligibility["reasons"])
        print(f"🚫 [Eligibility Gate] SKIP {company} - {role}: {reason}")
        db.save_application_record(
            company=company,
            title=role,
            location=location,
            match_score=0,
            core_capability_score=0,
            strategy="LOW",
            decision="SKIP",
            status="SKIPPED",
            dealbreaker_triggered=True,
            dealbreaker_reason=f"Eligibility gate: {reason}",
            job_url=job_url
        )
        return

    # 2. Run Grounded Match Evaluation
    matching_report = evaluate_candidate_match(jd_analysis=jd_analysis, threshold=60.0)
    overall_score = int(matching_report.deterministic_score)
    core_score = int(matching_report.core_capability_score)
    current_lifecycle_status = "ANALYZED"

    # 3. Formulate Application Strategy (EV Funnel)
    strategy = determine_application_strategy(
        company_name=company,
        role_title=role,
        jd_analysis=jd_analysis,
        matching_report=matching_report,
        career_constraints=CAREER_STRATEGY_CONSTRAINTS,
        job_url=job_url,
        source_platform=job.get('platform', '')
    )

    if strategy.decision == "SKIP":
        current_lifecycle_status = "SKIPPED"
    else:
        current_lifecycle_status = "SHORTLISTED"

    drive_resume_link = None
    drive_cover_letter_link = None

    # 4. Tailoring & Document Dispatch Gateway
    if strategy.decision == "APPLY" and strategy.should_tailor_resume == "YES":
        resume_res = run_resume_tailoring_workflow(
            jd_text=job["jd_text"],
            max_iterations=3,
            quality_threshold=85,
            jd_analysis=jd_analysis
        )

        if resume_res and resume_res.get("audit_report", {}).get("passed_audit"):
            tailored = resume_res["tailored_output"]
            doc_res = generate_tailored_resume_docx(
                company_name=company,
                role_title=role,
                tailored_summary=tailored["tailored_summary"],
                tailored_bullets=tailored["tailored_experience_bullets"]
            )
            drive_resume_link = doc_res.get('drive_url')
            current_lifecycle_status = "TAILORED"
            if not drive_resume_link:
                print(f"⚠️ Resume generated locally ({doc_res.get('local_path')}) but Drive upload failed — not marking READY_TO_APPLY.")

        # Only draft a cover letter once the resume itself is actually usable —
        # otherwise the job never reaches READY_TO_APPLY and the cover letter
        # (and its Drive upload) is wasted work.
        if generate_cover_letters and drive_resume_link:
            cl_res = run_cover_letter_workflow(
                jd_text=job["jd_text"],
                company_name=company,
                max_iterations=3,
                quality_threshold=85,
                jd_analysis=jd_analysis
            )

            if cl_res and cl_res.get("audit_report", {}).get("passed_audit"):
                cl_doc_res = generate_cover_letter_docx(
                    company_name=company,
                    role_title=role,
                    cover_letter_data=cl_res["cover_letter"]
                )
                drive_cover_letter_link = cl_doc_res.get('drive_url')

        if drive_resume_link:
            current_lifecycle_status = "READY_TO_APPLY"

    # 5. Persist Full Application Record with Rich Lifecycle State
    db.save_application_record(
        company=company,
        title=role,
        location=location,
        match_score=overall_score,
        core_capability_score=core_score,
        strategy=strategy.priority,
        decision=strategy.decision,
        status=current_lifecycle_status,
        dealbreaker_triggered=strategy.dealbreaker_triggered,
        dealbreaker_reason=strategy.dealbreaker_reason,
        drive_resume_link=drive_resume_link,
        drive_cover_letter_link=drive_cover_letter_link,
        job_url=job_url
    )


def _drop_dead_listings(db: DatabaseManager, applications: list) -> list:
    """
    READY_TO_APPLY records are re-emailed every day until the user changes their status, so postings
    go stale while sitting in the briefing. Re-check each URL right before sending: dead ones are
    marked DELETED in Firestore (so they never show up again) and removed from the email.
    """
    if not applications:
        return applications
    results = check_job_urls([a.get("job_url", "") for a in applications])
    live = []
    for app in applications:
        verdict = results.get(app.get("job_url", ""))
        if verdict and verdict.status == "DEAD":
            print(f"🪦 [Briefing Liveness] {app.get('company')} - {app.get('title')}: {verdict.reason} -> DELETED")
            db.update_application_status(app["company"], app["title"], "DELETED", note=f"Auto-detected dead URL: {verdict.reason}")
        else:
            live.append(app)
    print(f"🔗 Briefing liveness: {len(live)}/{len(applications)} listings still live.")
    return live


@observe(name="Supervisor Agent: Modular MCP Multi-Agent Run")
def run_modular_executive_pipeline(generate_cover_letters: bool = True):
    print("==================================================")
    print("🤖 SUPERVISOR AGENT: MODULAR MCP ORCHESTRATION")
    print("==================================================")

    db = DatabaseManager()

    # --------------------------------------------------------------------------
    # STEP 0: REFRESH MASTER PROFILE FROM LATEST RESUME (if one is present)
    # --------------------------------------------------------------------------
    print("\n📄 STEP 0: Checking mounted GCS volume & local folders for updated base resume...")
    try:
        resume_path = find_latest_resume_in_candidate_folder()
        if resume_path:
            print(f"🧠 Found resume '{resume_path.name}' — regenerating master_profile.json...")
            generate_master_profile(str(resume_path))
            print("✅ STEP 0 COMPLETE: master_profile.json refreshed from latest resume.")
        else:
            print(
                "ℹ️ No resume found in mounted GCS base_resume/ folder or local folder. Using existing master_profile.json as-is.")
    except Exception as e:
        print(f"⚠️ Warning during master profile regeneration: {str(e)}. Proceeding with existing master_profile.json.")

    # --------------------------------------------------------------------------
    # STEP 1: INDEPENDENT LINKEDIN HIRING MANAGER DISCOVERY
    # --------------------------------------------------------------------------
    if MCP_TOGGLES.get("linkedin_hiring_posts"):
        print("\n🎯 STEP 1: Discovering & Processing Hiring Managers on LinkedIn...")
        try:
            leads = search_hiring_manager_posts(
                search_queries=None,  # Use module's optimized natural-language DEFAULT_HIRING_POST_ROLES
                locations=MASTER_LOCATIONS,
                limit_per_pattern=2  # 4 roles x 4 patterns = 16 sequential actor calls; kept small to avoid overload
            )

            profile = _load_profile()
            processed_leads_count = 0

            for idx, lead in enumerate(leads):
                manager_name = lead.get('manager_name', 'Hiring Manager')
                company_name = lead.get('company') or 'Tech Company'
                post_url = lead.get('post_url', '')

                if db.is_hiring_lead_processed(post_url=post_url, manager_name=manager_name, company=company_name):
                    print(f"⏭️ Skipping previously processed lead: {manager_name} ({company_name})")
                    continue

                print(f"📩 Drafting DM [{idx + 1}/{len(leads)}]: {manager_name} ({company_name})")
                dm = generate_hiring_manager_dm(lead, profile)

                if not dm.startswith("[OUTREACH SKIPPED"):
                    db.save_hiring_lead_record(
                        manager_name=manager_name,
                        manager_title=lead.get('manager_title', ''),
                        company=company_name,
                        post_url=post_url,
                        post_text=lead.get('post_text', ''),
                        drafted_dm=dm
                    )
                    processed_leads_count += 1

            print(f"✅ STEP 1 COMPLETE: {processed_leads_count} new hiring manager DMs saved to Firestore.")
        except Exception as e:
            print(f"⚠️ Warning during hiring manager discovery: {str(e)}")

    # --------------------------------------------------------------------------
    # STEP 2: MULTI-PLATFORM JOB BOARD & ATS INGESTION
    # --------------------------------------------------------------------------
    print("\n🌐 STEP 2: Ingesting Job Listings across Enabled Platform MCPs...")
    raw_jobs = _collect_raw_jobs()

    seen_signatures = set()
    all_jobs = []

    for j in raw_jobs:
        company = j.get('company', '').strip()
        role = j.get('role', '').strip()
        location_raw = j.get('location', 'India')
        # Defensive normalization: some sources may (incorrectly) return a list of
        # location names instead of a plain string. Guard against this regardless
        # of source, so a future MCP regression doesn't crash the whole pipeline.
        if isinstance(location_raw, list):
            location = ", ".join(str(x) for x in location_raw).strip() or "India"
        else:
            location = str(location_raw).strip() or "India"
        sig = f"{company.lower()}:{role.lower()}"

        if any(ex_comp in company.lower() for ex_comp in CAREER_STRATEGY_CONSTRAINTS["excluded_companies"]):
            continue
        if not is_location_eligible(location, MASTER_LOCATIONS):
            continue
        if sig in seen_signatures or db.is_job_processed(company, role):
            continue

        seen_signatures.add(sig)
        all_jobs.append(j)

    print(f"✅ Deduplication Summary: {len(all_jobs)} new DISCOVERED job leads retained.")

    # --------------------------------------------------------------------------
    # STEP 3: MULTI-AGENT PROCESSING & STATE TRANSITION PIPELINE
    # --------------------------------------------------------------------------
    for idx, job in enumerate(all_jobs):
        print(f"\n⚙️ PROCESSING [{idx + 1}/{len(all_jobs)}]: {job.get('company')} - {job.get('role')}")
        try:
            _process_single_job(job, db, generate_cover_letters)
        except Exception as e:
            # Nothing is persisted for this job, so it is retried automatically next run.
            print(f"❌ Failed processing {job.get('company')} - {job.get('role')}: {str(e)}. Skipping; will retry next run.")

    # --------------------------------------------------------------------------
    # STEP 4: DAILY EXECUTIVE EMAIL DISPATCH
    # --------------------------------------------------------------------------
    print("\n📧 STEP 4: Generating Daily Executive Briefing & Email Dispatch...")
    daily_summary = db.get_daily_standup_summary()
    daily_summary["job_applications"] = _drop_dead_listings(db, daily_summary["job_applications"])

    if daily_summary["job_applications"] or daily_summary["hiring_leads"]:
        try:
            send_executive_briefing(daily_summary)
        except Exception as e:
            print(f"❌ Executive briefing failed: {str(e)}")

    print("\n" + generate_daily_standup_report(applications=daily_summary["job_applications"]))


if __name__ == "__main__":
    run_modular_executive_pipeline(generate_cover_letters=True)
