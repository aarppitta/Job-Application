"""Find the people behind a job (recruiter, HR, engineering manager) and, only when you ask, their work email.

Free tiers only, tried in this order until one gives an answer:
  1. Apollo   (APOLLO_API_KEY)   people search costs 0 credits; revealing an email costs 1 credit.
                                  Apollo's free API needs an account registered with a work email.
  2. Hunter   (HUNTER_API_KEY)   50 credits/month free. One domain search (people + emails) = 1 credit.
  3. Prospeo  (PROSPEO_API_KEY)  100 credits/month free. Search = 1 credit per page, email = 1 credit.
Keys live only in environment variables (Vercel → Settings → Environment Variables) and are never returned.
No phone numbers: they cost 8-10 credits each, and cold calls to HR are unwelcome (and restricted in Germany).
Nothing is ever sent from the app: you copy the note/email and send it yourself.
"""
import os
import re
from urllib.parse import urlparse

import httpx

TIMEOUT = 20
# People worth writing to about a job, best first.
TITLES = ["recruiter", "technical recruiter", "talent acquisition", "talent partner", "hr business partner",
          "people partner", "head of people", "engineering manager", "head of engineering", "cto",
          "vp engineering", "software engineering manager"]
# Hosts that belong to job boards / ATSs, never the employer's own domain.
NOT_EMPLOYER = re.compile(
    r"greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|personio\.(de|com)|smartrecruiters\.com|myworkdayjobs\.com|"
    r"workday\.com|recruitee\.com|join\.com|linkedin\.com|indeed\.|stepstone\.|glassdoor\.|himalayas\.app|arbeitnow\.com|"
    r"remotive\.com|remoteok\.com|weworkremotely\.com|teamtailor\.com|bamboohr\.com|jobvite\.com|icims\.com|"
    r"successfactors\.|softgarden\.|rippling\.com|breezy\.hr|jobs\.lever|wellfound\.com|xing\.com|google\.com", re.I)


class FinderError(Exception):
    """A provider refused (no key, no credits, account not eligible). The message is safe to show."""


def keys() -> dict[str, str]:
    return {name: os.environ.get(f"{name.upper()}_API_KEY", "").strip() for name in ("apollo", "hunter", "prospeo")}


def status() -> dict:
    k = keys()
    return {"apollo": bool(k["apollo"]), "hunter": bool(k["hunter"]), "prospeo": bool(k["prospeo"]),
            "any": any(k.values())}


def guess_domain(job) -> str | None:
    """The employer's own website domain, from the job's company URL or apply link (never an ATS host)."""
    for url in (job.company_url, job.application_url, job.source_url):
        if not url:
            continue
        host = (urlparse(url if "//" in url else f"https://{url}").hostname or "").lower()
        if host and not NOT_EMPLOYER.search(host):
            parts = host.split(".")
            if parts[0] in ("www", "jobs", "careers", "karriere", "apply", "boards", "job"):
                parts = parts[1:]
            if len(parts) >= 2:
                return ".".join(parts)
    return None


def clean_domain(value: str | None) -> str | None:
    if not value:
        return None
    host = (urlparse(value if "//" in value else f"https://{value}").hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    return host if "." in host else None


def kind_for(title: str) -> str:
    t = (title or "").lower()
    if re.search(r"recruit|sourc", t):
        return "recruiter"
    if re.search(r"talent|people|\bhr\b|human resources|personal", t):
        return "talent_acquisition"
    if re.search(r"head of|director|vp|vice president|cto|chief", t):
        return "department_head"
    if re.search(r"manager|lead", t):
        return "hiring_manager"
    return "referral"


def _person(provider: str, pid: str | None, first: str, last: str, title: str, linkedin: str | None,
            email: str | None = None, email_status: str | None = None) -> dict:
    name = " ".join(p for p in (first, last) if p).strip()
    return {"provider": provider, "provider_id": pid, "name": name or "(name hidden)", "role": title or "",
            "kind": kind_for(title), "linkedin_url": linkedin or None, "email": email or None,
            "email_status": email_status, "has_email_hint": bool(email)}


def _check(r: httpx.Response, provider: str) -> dict:
    if r.status_code in (401, 403):
        raise FinderError(f"{provider} refused the key or this account isn't allowed to use the API"
                          + (" (Apollo's free API needs an account made with a work email)" if provider == "Apollo" else "") + ".")
    if r.status_code == 429:
        raise FinderError(f"{provider}: monthly free credits or rate limit used up.")
    try:
        data = r.json()
    except ValueError:
        raise FinderError(f"{provider} answered with an error ({r.status_code}).")
    if r.status_code >= 400:
        code = data.get("error_code") or data.get("error") or (data.get("errors") or [{}])[0].get("details") or r.status_code
        if code == "NO_MATCH":
            return {}
        raise FinderError(f"{provider}: {code}")
    return data


# ------------------------------------------------------------------ people search

def _apollo_people(key: str, domain: str | None, company: str) -> list[dict]:
    params: list = [("per_page", "10"), ("page", "1")]
    params += [("person_titles[]", t) for t in TITLES]
    if domain:
        params.append(("q_organization_domains_list[]", domain))
    else:
        params.append(("q_keywords", company))
    r = httpx.post("https://api.apollo.io/api/v1/mixed_people/api_search", params=params, timeout=TIMEOUT,
                   headers={"X-Api-Key": key, "Content-Type": "application/json", "Cache-Control": "no-cache"})
    data = _check(r, "Apollo")
    out = []
    for p in data.get("people", []):
        last = p.get("last_name") or p.get("last_name_obfuscated") or ""
        out.append(_person("apollo", p.get("id"), p.get("first_name") or "", last, p.get("title") or "",
                           p.get("linkedin_url")))
        out[-1]["has_email_hint"] = bool(p.get("has_email"))
    return out


def _hunter_people(key: str, domain: str | None, company: str) -> tuple[list[dict], str | None]:
    params = {"api_key": key, "limit": 10, "type": "personal", "department": "hr,it,management,executive"}
    params.update({"domain": domain} if domain else {"company": company})
    data = _check(httpx.get("https://api.hunter.io/v2/domain-search", params=params, timeout=TIMEOUT), "Hunter")
    found = (data.get("data") or {})
    out = []
    for e in found.get("emails", []):
        status = (e.get("verification") or {}).get("status") or e.get("provenance")
        out.append(_person("hunter", None, e.get("first_name") or "", e.get("last_name") or "", e.get("position") or "",
                           e.get("linkedin"), e.get("value"), status))
    return out, found.get("domain")


def _prospeo_people(key: str, domain: str | None, company: str) -> list[dict]:
    if not domain:
        return []
    body = {"page": 1, "filters": {"company": {"websites": {"include": [domain]}},
                                   "person_job_title": {"include": TITLES[:8]}}}
    data = _check(httpx.post("https://api.prospeo.io/search-person", json=body, timeout=TIMEOUT,
                             headers={"X-KEY": key, "Content-Type": "application/json"}), "Prospeo")
    out = []
    for item in data.get("results", []):
        p = item.get("person") or {}
        out.append(_person("prospeo", p.get("person_id"), p.get("first_name") or "", p.get("last_name") or "",
                           p.get("current_job_title") or p.get("job_title") or "", p.get("linkedin_url")))
    return out


def find_people(job, domain: str | None = None) -> dict:
    """People at the job's company, best roles first. Emails only where the provider gives them for free with the search."""
    k = keys()
    if not any(k.values()):
        raise FinderError("No contact-finder key yet. Add APOLLO_API_KEY and/or HUNTER_API_KEY in Vercel → Settings → "
                          "Environment Variables, then redeploy.")
    domain = clean_domain(domain) or guess_domain(job)
    errors: list[str] = []
    people: list[dict] = []
    used: str | None = None
    for name, fn in (("apollo", _apollo_people), ("hunter", _hunter_people), ("prospeo", _prospeo_people)):
        if not k[name]:
            continue
        try:
            result = fn(k[name], domain, job.company)
            if name == "hunter":
                result, found_domain = result
                domain = domain or found_domain
            if result:
                people, used = result, name
                break
        except FinderError as e:
            errors.append(str(e))
        except httpx.HTTPError:
            errors.append(f"{name.title()} didn't answer (network). Try again in a minute.")
    order = {"recruiter": 0, "talent_acquisition": 1, "hiring_manager": 2, "department_head": 3, "referral": 4}
    people.sort(key=lambda p: order.get(p["kind"], 5))
    return {"domain": domain, "provider": used, "people": people[:10], "errors": errors}


# ------------------------------------------------------------------ email for one person (on click only)

def _split(name: str) -> tuple[str, str]:
    parts = [p for p in re.sub(r"\(.*?\)", "", name or "").split() if p]
    return (parts[0], " ".join(parts[1:])) if parts else ("", "")


def find_email(contact, domain: str | None) -> dict:
    """Work email for one saved person. Tries Apollo → Hunter → Prospeo; each costs 1 credit only when found."""
    k = keys()
    first, last = _split(contact.name)
    errors = []
    if k["apollo"] and (contact.provider == "apollo" and contact.provider_id or (first and last and domain)):
        try:
            body = {"id": contact.provider_id} if contact.provider == "apollo" and contact.provider_id else \
                {"first_name": first, "last_name": last, "domain": domain}
            data = _check(httpx.post("https://api.apollo.io/api/v1/people/match", json=body, timeout=TIMEOUT,
                                     headers={"X-Api-Key": k["apollo"], "Content-Type": "application/json"}), "Apollo")
            p = data.get("person") or {}
            if p.get("email") and "email_not_unlocked" not in p["email"]:
                return {"email": p["email"], "email_status": p.get("email_status") or "apollo",
                        "name": p.get("name"), "linkedin_url": p.get("linkedin_url"), "provider": "apollo"}
        except (FinderError, httpx.HTTPError) as e:
            errors.append(str(e) or "Apollo didn't answer.")
    if k["hunter"] and first and last and domain:
        try:
            data = _check(httpx.get("https://api.hunter.io/v2/email-finder", timeout=TIMEOUT, params={
                "api_key": k["hunter"], "domain": domain, "first_name": first, "last_name": last}), "Hunter")
            d = data.get("data") or {}
            if d.get("email"):
                return {"email": d["email"], "email_status": (d.get("verification") or {}).get("status") or f"score {d.get('score')}",
                        "linkedin_url": d.get("linkedin_url"), "provider": "hunter"}
        except (FinderError, httpx.HTTPError) as e:
            errors.append(str(e) or "Hunter didn't answer.")
    if k["prospeo"] and (contact.linkedin_url or (contact.provider == "prospeo" and contact.provider_id) or (first and last and domain)):
        try:
            person = {"person_id": contact.provider_id} if contact.provider == "prospeo" and contact.provider_id else \
                {"linkedin_url": contact.linkedin_url} if contact.linkedin_url else \
                {"first_name": first, "last_name": last, "company_website": domain}
            data = _check(httpx.post("https://api.prospeo.io/enrich-person", json={"only_verified_email": True, "data": person},
                                     timeout=TIMEOUT, headers={"X-KEY": k["prospeo"], "Content-Type": "application/json"}), "Prospeo")
            email = ((data.get("person") or {}).get("email") or {})
            value = email.get("email") if isinstance(email, dict) else email
            if value:
                return {"email": value, "email_status": (email.get("status") if isinstance(email, dict) else None) or "verified",
                        "provider": "prospeo"}
        except (FinderError, httpx.HTTPError) as e:
            errors.append(str(e) or "Prospeo didn't answer.")
    if not any(k.values()):
        errors.append("No contact-finder key yet (Vercel → Settings → Environment Variables).")
    elif not (first and last) and not contact.linkedin_url:
        errors.append("Need the person's full name (or LinkedIn link) to look up an email.")
    elif not domain:
        errors.append("Need the company's website domain (e.g. company.com).")
    return {"email": None, "errors": errors or ["No email found for this person."]}
