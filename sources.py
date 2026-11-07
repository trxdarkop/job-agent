# Verified live 2026-11-06: every slug returned HTTP 200 from the board API.
# 427 of the previous 583 boards had gone 404 (companies that moved ATS); those
# were re-probed across Greenhouse/Lever/Ashby and re-added wherever they landed.
GREENHOUSE_COMPANIES = [
    "affirm", "airbnb", "airtable", "algolia", "alphasense", "anthropic",
    "asana", "attentive", "axonius", "betterment", "beyondfinance", "bird",
    "bitgo", "bitwarden", "blend", "block", "braze", "brex",
    "bringg", "britive", "buildkite", "butcherbox", "calendly", "calm",
    "cameo", "carta", "celonis", "checkr", "chime", "cloudflare",
    "cockroachlabs", "coinbase", "contentful", "conviva", "coreweave", "coursera",
    "cribl", "databricks", "datadog", "dataiku", "descript", "dialpad",
    "disco", "discord", "drivewealth", "dropbox", "duolingo", "echo",
    "elastic", "epicgames", "exiger", "faire", "fastly", "figma",
    "fireblocks", "fivetran", "flatironhealth", "fleet", "flexport", "forter",
    "forward", "gemini", "gitlab", "gusto", "hellofresh", "homelight",
    "honeycomb", "humaninterest", "imply", "inflectionai", "instacart", "intercom",
    "khanacademy", "klaviyo", "komodohealth", "labelbox", "lattice", "launchdarkly",
    "lendingtree", "lightningai", "liveperson", "lob", "lokalise", "lyft",
    "melio", "mercury", "mindbody", "mixpanel", "mongodb", "motive",
    "netlify", "nextdoor", "nuro", "okta", "onemedical", "orcasecurity",
    "oscar", "pacvue", "pagerduty", "peloton", "pendo", "pinterest",
    "planetscale", "proof", "qualtrics", "radar", "ramp", "reddit",
    "relaypayments", "riotgames", "riskified", "robinhood", "roblox", "rubrik",
    "samsara", "scaleai", "sendbird", "slice", "smartsheet", "sofi",
    "squarespace", "stitchfix", "stripe", "sumologic", "tailscale", "tanium",
    "toast", "togetherai", "twilio", "twitch", "typeform", "udemy",
    "underdog", "vast", "vercel", "verkada", "viseai", "waymo",
    "webflow", "workato", "wunderkind", "yotpo", "zscaler",
]

# Verified live 2026-11-06.
LEVER_COMPANIES = [
    "alloy", "anchorage", "angellist", "apryse", "articulate", "authentic8",
    "brilliant", "conversica", "d2l", "employ", "fundrise", "gopuff",
    "jumpcloud", "mindtickle", "neon", "outreach", "palantir", "patch",
    "quantcast", "reply", "ro", "secureframe", "skio", "sonatype",
    "spotify", "veeva", "wealthfront", "zoox",
]

# Big-tech / Fortune-500 companies on Workday (verified working)
# Each entry is the tuple needed by fetch_workday(tenant_dict).
WORKDAY_COMPANIES = [
    {"name": "NVIDIA",     "tenant": "nvidia",     "host": "wd5",  "site": "NVIDIAExternalCareerSite"},
    {"name": "Salesforce", "tenant": "salesforce", "host": "wd12", "site": "External_Career_Site"},
    {"name": "Intel",      "tenant": "intel",      "host": "wd1",  "site": "External"},
    {"name": "Adobe",      "tenant": "adobe",      "host": "wd5",  "site": "external_experienced"},
    {"name": "Mastercard", "tenant": "mastercard", "host": "wd1",  "site": "CorporateCareers"},
    {"name": "Boeing",     "tenant": "boeing",     "host": "wd1",  "site": "EXTERNAL_CAREERS"},
    {"name": "Walmart",    "tenant": "walmart",    "host": "wd5",  "site": "WalmartExternal"},
]


# Verified live 2026-11-06.
ASHBY_COMPANIES = [
    "1password", "airbyte", "alchemy", "amplitude", "andela", "angi",
    "anyscale", "appfolio", "astronomer", "baseten", "benchling", "benevity",
    "brigit", "browserbase", "character", "chilipiper", "circle", "clerk",
    "clickhouse", "clickup", "cohere", "color-health", "cursor", "deepl",
    "demandbase", "doppler", "dovetail", "drata", "drivewealth", "dune",
    "e2b", "elevenlabs", "eliseai", "envoy", "expensify", "fullstory",
    "hightouch", "homebase", "hopper", "hyperscience", "illumio", "inngest",
    "insitro", "lancedb", "langchain", "lemonade", "lightning", "lightspeedhq",
    "linear", "llamaindex", "lumos", "mapbox", "melio-payments", "mem0",
    "miro", "modal", "moderntreasury", "motherduck", "neon", "nerdwallet",
    "nomad", "nomic", "noom-inc", "notion", "nylas", "openai",
    "orca", "paradox", "perplexity", "persona", "phantom", "pinecone",
    "plaid", "posthog", "prefect", "radar", "ramp", "recharge",
    "relay", "render", "replit", "resend", "roboflow", "sentry",
    "slate", "snowflake", "snyk", "strava", "stytch", "supabase",
    "svix", "temporal", "triggerdev", "uniswap", "unstructured", "upside",
    "vanta", "vastai", "vector", "vercel", "virtahealth", "weaviate",
    "webflow", "workos", "zapier", "zefr",
]


# Broad public job-board coverage beyond direct ATS lists. These boards often
# surface smaller and mid-market companies that do not show up in curated
# Greenhouse/Lever/Ashby lists.
WORKABLE_COMPANIES = [
    # Tech/startups
    "canonical", "truelogic", "crossover", "netguru", "bairesdev",
    "ciandt", "dataart", "thoughtworks", "xteam", "toptal",
    "komoot", "brave", "automattic", "hotjar", "toggl", "pleo",
    "goodnotes", "usercentrics", "n8n", "prezi", "payhawk",
    "scaleway", "octopusdeploy", "aircall", "contentsquare",
    # Services/vendors frequently posting software roles
    "collabera", "roberthalf", "vdart", "tanisha-systems", "teksystems",
    "insightglobal", "randstad", "apex-systems", "kforce",
    "motion-recruitment", "akkodis", "yoh", "brooksource", "bcforward",
    "artech", "intelliswift", "compunnel", "mindlance",
    "pyramid-consulting", "infovision", "experis", "judge-group",
    "spectraforce", "innova-solutions", "eliassen-group",
    "matlen-silver", "beacon-hill", "rose-international",
]


SMARTRECRUITERS_COMPANIES = [
    {"name": "Tanisha Systems", "id": "TanishaSystems"},
    # Direct employers on SmartRecruiters-style boards.
    {"name": "ServiceNow", "id": "ServiceNow"},
    {"name": "Bosch", "id": "BoschGroup"},
    {"name": "Western Digital", "id": "WesternDigital"},
]


# Companies that often post roles on behalf of end clients. The values are
# aliases used to tag incoming rows as vendor postings no matter which source
# supplied the job.
VENDOR_COMPANY_ALIASES = {
    "Collabera": ["collabera"],
    "KPMG": ["kpmg"],
    "Robert Half": ["robert half", "roberthalf"],
    "VDart": ["vdart", "v dart"],
    "Tanisha Systems": ["tanisha systems", "tanishasystems"],
    "TEKsystems": ["teksystems", "tek systems"],
    "Insight Global": ["insight global"],
    "Randstad": ["randstad"],
    "Apex Systems": ["apex systems", "apexsystems"],
    "Kforce": ["kforce"],
    "Motion Recruitment": ["motion recruitment"],
    "Mondo": ["mondo"],
    "Akkodis": ["akkodis", "modis"],
    "Yoh": ["yoh"],
    "Brooksource": ["brooksource"],
    "BCforward": ["bcforward", "bc forward"],
    "Artech": ["artech"],
    "Intelliswift": ["intelliswift"],
    "Compunnel": ["compunnel"],
    "Mindlance": ["mindlance"],
    "Syntricate": ["syntricate"],
    "Pyramid Consulting": ["pyramid consulting"],
    "InfoVision": ["infovision", "info vision"],
    "Experis": ["experis"],
    "ManpowerGroup": ["manpowergroup", "manpower group"],
    "The Judge Group": ["the judge group", "judge group"],
    "Tech Mahindra": ["tech mahindra"],
    "LTIMindtree": ["ltimindtree", "lti mindtree"],
    "Infosys": ["infosys"],
    "TCS": ["tata consultancy services", "tcs"],
    "Wipro": ["wipro"],
    "Cognizant": ["cognizant"],
    "HCLTech": ["hcltech", "hcl technologies", "hcl"],
    "Capgemini": ["capgemini"],
    "NTT DATA": ["ntt data"],
    "EPAM": ["epam"],
    "Slalom": ["slalom"],
    "Deloitte": ["deloitte"],
    "PwC": ["pwc", "pricewaterhousecoopers"],
    "EY": ["ernst & young", "ey"],
    "Accenture": ["accenture"],
    "CGI": ["cgi"],
    "Perficient": ["perficient"],
    "Globant": ["globant"],
    "Persistent Systems": ["persistent systems"],
    "UST": ["ust global", "ust"],
    "Hexaware": ["hexaware"],
    "Virtusa": ["virtusa"],
    "Mphasis": ["mphasis"],
    "Softpath": ["softpath"],
    "SPECTRAFORCE": ["spectraforce"],
    "Innova Solutions": ["innova solutions"],
    "Actalent": ["actalent"],
    "Eliassen Group": ["eliassen group"],
    "Matlen Silver": ["matlen silver"],
    "Mitchell Martin": ["mitchell martin"],
    "Beacon Hill": ["beacon hill"],
    "Rose International": ["rose international"],
    "Strategic Staffing Solutions": [
        "strategic staffing solutions",
        "strategic staffing",
        "s3",
    ],
    "Systel": ["systel"],
    "Tekwissen": ["tekwissen"],
    "Emonics": ["emonics"],
    "Lorven Technologies": ["lorven technologies"],
}


def _dedupe(items, key=None):
    seen = set()
    out = []
    for item in items:
        marker = key(item) if key else item
        if marker in seen:
            continue
        seen.add(marker)
        out.append(item)
    return out


GREENHOUSE_COMPANIES = _dedupe(GREENHOUSE_COMPANIES)
LEVER_COMPANIES = _dedupe(LEVER_COMPANIES)
ASHBY_COMPANIES = _dedupe(ASHBY_COMPANIES)
WORKABLE_COMPANIES = _dedupe(WORKABLE_COMPANIES)
WORKDAY_COMPANIES = _dedupe(
    WORKDAY_COMPANIES,
    key=lambda item: (
        item.get("name", ""),
        item.get("tenant", ""),
        item.get("host", ""),
        item.get("site", ""),
    ),
)
SMARTRECRUITERS_COMPANIES = _dedupe(
    SMARTRECRUITERS_COMPANIES,
    key=lambda item: (item.get("name", ""), item.get("id", "")),
)
