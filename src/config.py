import re
from typing import Dict, List, Pattern, Tuple

# Таймаути та базові налаштування HTTP
DEFAULT_HTTP_TIMEOUT: float = 10.0
ATS_PROBE_TIMEOUT: float = 8.0
CAREERS_PAGE_TIMEOUT: float = 8.0
MAX_CAREERS_PAGES_TO_CHECK: int = 4

CAREERS_CANDIDATE_PATHS: Tuple[str, ...] = (
    "/careers",
    "/jobs",
    "/company/careers",
    "/about/careers",
    "/join-us",
    "/work-with-us",
)

# Провайдери ATS (порядок пріоритету для прямого API-пробінгу)
SUPPORTED_ATS_PROVIDERS: Tuple[str, ...] = (
    "greenhouse",
    "ashby",
    "lever",
    "workable",
    "smartrecruiters",
    "recruitee",
    "personio",
)

# Каталог технологій: категорія -> (канонічна назва, regex-патерн, case_sensitive)
# Використовуємо точні межі слів і контекст, щоб уникнути хибних спрацювань.
RAW_TECH_CATALOG: Dict[str, List[Tuple[str, str, bool]]] = {
    "crm": [
        ("Salesforce", r"\bsalesforce(?:\s+crm)?\b", False),
        ("Salesforce CPQ", r"\bsalesforce\s+cpq\b|\bsfdc\s+cpq\b", False),
        ("HubSpot", r"\bhubspot\b", False),
        ("Pipedrive", r"\bpipedrive\b", False),
        ("Zoho CRM", r"\bzoho\s+crm\b", False),
        ("Microsoft Dynamics 365", r"\bdynamics\s*365\b|\bms\s+dynamics\b", False),
        ("Attio", r"\battio\b", False),
        ("Close CRM", r"\bclose\s+crm\b|\bclose\.com\b", False),
        ("Zendesk Sell", r"\bzendesk\s+sell\b", False),
    ],
    "martech": [
        ("Marketo", r"\bmarketo\b", False),
        ("Pardot", r"\bpardot\b|\bsalesforce\s+(?:marketing\s+cloud\s+)?account\s+engagement\b", False),
        ("Klaviyo", r"\bklaviyo\b", False),
        ("Braze", r"\bbraze\b", False),
        ("Customer.io", r"\bcustomer\.io\b", False),
        ("Iterable", r"\biterable\b", False),
        ("Mailchimp", r"\bmailchimp\b", False),
        ("ActiveCampaign", r"\bactivecampaign\b", False),
        ("Eloqua", r"\beloqua\b", False),
        ("6sense", r"\b6sense\b", False),
        ("Demandbase", r"\bdemandbase\b", False),
        ("Clearbit", r"\bclearbit\b", False),
        ("ZoomInfo", r"\bzoominfo\b", False),
        ("Apollo.io", r"\bapollo\.io\b", False),
        ("Clay", r"\bclay\.com\b|\bclay\s+(?:workflows?|enrichment|tables?)\b", False),
        ("Outreach", r"\bOutreach\.io\b|\bOutreach\s+(?:sequences?|cadences?|sales|platform|admin)\b", True),
        ("Salesloft", r"\bsalesloft\b", False),
        ("Gong", r"\bgong\.io\b|\bgong\s+(?:revenue|calls?|intelligence)\b", False),
        ("Chili Piper", r"\bchili\s*piper\b", False),
        ("LeanData", r"\bleandata\b", False),
        ("Qualified", r"\bqualified\.com\b", False),
        ("Drift", r"\bdrift\s+(?:chat|playbooks?|conversational)\b", False),
        ("Intercom", r"\bintercom\b", False),
        ("Zendesk", r"\bzendesk\b", False),
        ("Gainsight", r"\bgainsight\b", False),
        ("Optimizely", r"\boptimizely\b", False),
        ("VWO", r"\bvwo\b|\bvisual\s+website\s+optimizer\b", False),
        ("LaunchDarkly", r"\blaunchdarkly\b", False),
        ("Statsig", r"\bstatsig\b", False),
        ("Webflow", r"\bwebflow\b", False),
        ("Contentful", r"\bcontentful\b", False),
        ("Sanity", r"\bsanity\.io\b|\bsanity\s+cms\b", False),
        ("WordPress", r"\bwordpress\b", False),
        ("Ahrefs", r"\bahrefs\b", False),
        ("SEMrush", r"\bsemrush\b", False),
    ],
    "analytics_and_tracking": [
        ("Google Analytics 4", r"\bga4\b|\bgoogle\s+analytics(?:\s*4)?\b", False),
        (
            "Google Tag Manager",
            r"\bgoogle\s+tag\s+manager\b"
            r"|\bgtm\b(?=\s*(?:container|tags?|tracking|datalayer|pixels?|setup|implementation))"
            r"|(?:ga4|google\s+analytics|datalayer|tag\s+management)[\s,/&-]{1,12}\bgtm\b",
            False,
        ),
        ("Server-Side GTM", r"\bsgtm\b|\bserver[- ]side\s+(?:gtm|tagging|tracking)\b", False),
        ("Segment", r"\btwillio\s+segment\b|\btwilio\s+segment\b|\bsegment\s+(?:cdp|events?|tracking|analytics)\b|\bsegment\.io\b", False),
        ("RudderStack", r"\brudderstack\b", False),
        ("mParticle", r"\bmparticle\b", False),
        ("Amplitude", r"\bamplitude\b", False),
        ("Mixpanel", r"\bmixpanel\b", False),
        ("PostHog", r"\bposthog\b", False),
        ("Heap", r"\bheap\s+analytics\b", False),
        ("FullStory", r"\bfullstory\b", False),
        ("Hotjar", r"\bhotjar\b", False),
        ("Pendo", r"\bpendo\b", False),
        ("Google Ads", r"\bgoogle\s+ads\b|\badwords\b", False),
        ("Meta Ads", r"\bmeta\s+ads\b|\bfacebook\s+ads\b|\bmeta\s+pixel\b|\bconversions?\s+api\b|\bcapi\b", False),
        ("LinkedIn Ads", r"\blinkedin\s+ads\b|\blinkedin\s+campaign\s+manager\b", False),
        ("TikTok Ads", r"\btiktok\s+ads\b", False),
        ("Google Consent Mode", r"\bconsent\s+mode(?:\s+v2)?\b|\bonetrust\b|\bcookiebot\b", False),
    ],
    "data_and_bi": [
        ("Snowflake", r"\bsnowflake\b", False),
        ("BigQuery", r"\bbigquery\b", False),
        ("Databricks", r"\bdatabricks\b", False),
        ("Amazon Redshift", r"\bredshift\b", False),
        ("ClickHouse", r"\bclickhouse\b", False),
        ("dbt", r"\bdbt\b", True),
        ("Airflow", r"\bairflow\b", False),
        ("Dagster", r"\bdagster\b", False),
        ("Prefect", r"\bprefect\b", False),
        ("Fivetran", r"\bfivetran\b", False),
        ("Airbyte", r"\bairbyte\b", False),
        ("Hightouch", r"\bhightouch\b", False),
        ("Census", r"\bcensus\s+(?:reverse\s+etl|data)\b", False),
        ("Looker", r"\blooker(?:\s+studio)?\b", False),
        ("Tableau", r"\btableau\b", False),
        ("Power BI", r"\bpower\s*bi\b", False),
        ("Metabase", r"\bmetabase\b", False),
        ("Sigma Computing", r"\bsigma\s+computing\b", False),
        ("Mode Analytics", r"\bmode\s+analytics\b", False),
        ("Apache Spark", r"\bpyspark\b|\bapache\s+spark\b", False),
        ("Apache Kafka", r"\bkafka\b", False),
        ("SQL", r"\bsql\b", True),
    ],
    "cloud_and_devops": [
        ("AWS", r"\baws\b|\bamazon\s+web\s+services\b", False),
        ("Google Cloud (GCP)", r"\bgcp\b|\bgoogle\s+cloud(?:\s+platform)?\b", False),
        ("Microsoft Azure", r"\bazure\b", False),
        ("Kubernetes", r"\bkubernetes\b|\bk8s\b", False),
        ("Docker", r"\bdocker\b", False),
        ("Terraform", r"\bterraform\b", False),
        ("Pulumi", r"\bpulumi\b", False),
        ("Cloudflare", r"\bcloudflare\b", False),
        ("Vercel", r"\bvercel\b", False),
        ("Datadog", r"\bdatadog\b", False),
        ("Grafana", r"\bgrafana\b", False),
        ("Prometheus", r"\bprometheus\b", False),
        ("Sentry", r"\bsentry\b", False),
        ("New Relic", r"\bnew\s+relic\b", False),
        ("GitHub Actions", r"\bgithub\s+actions\b", False),
        ("GitLab CI", r"\bgitlab\s+ci\b", False),
        ("CircleCI", r"\bcircleci\b", False),
        ("Okta", r"\bokta\b", False),
        ("Auth0", r"\bauth0\b", False),
    ],
    "engineering": [
        ("Python", r"\bpython\b", False),
        ("TypeScript", r"\btypescript\b", False),
        ("JavaScript", r"\bjavascript\b", False),
        ("React", r"\breact(?:\.js|js)?\b", False),
        ("Next.js", r"\bnext\.js\b|\bnextjs\b", False),
        (
            "Vue.js",
            r"\b(?:[Vv]ue\.js|[Vv]uejs)\b|\bVue\b(?=\s*[,/)]|\s+(?:2|3|and|or|router|frontend|framework|developer|engineer))",
            True,
        ),
        ("Angular", r"\bangular\b", False),
        ("Node.js", r"\bnode\.js\b|\bnodejs\b", False),
        ("Go", r"\bgolang\b|\bGo\b(?=\s*[,/)]|\s+(?:and|or|microservices|backend|services|developer|engineer))", True),
        ("Rust", r"\brust\b", False),
        ("Java", r"\bjava\b", False),
        ("Kotlin", r"\bkotlin\b", False),
        ("Swift", r"\bswift\b", False),
        ("C#", r"(?:^|[\s,(/])c#(?=[\s,)/.]|$)", False),
        ("C++", r"(?:^|[\s,(/])c\+\+(?=[\s,)/.]|$)", False),
        ("Ruby on Rails", r"\bruby\s+on\s+rails\b|\bror\b", False),
        ("PHP", r"\bphp\b", False),
        ("GraphQL", r"\bgraphql\b", False),
        ("PostgreSQL", r"\bpostgres(?:ql)?\b", False),
        ("MySQL", r"\bmysql\b", False),
        ("MongoDB", r"\bmongodb\b", False),
        ("Redis", r"\bredis\b", False),
        ("Elasticsearch", r"\belasticsearch\b", False),
        ("Playwright", r"\bplaywright\b", False),
        ("Cypress", r"\bcypress\b", False),
        ("PyTorch", r"\bpytorch\b", False),
        ("TensorFlow", r"\btensorflow\b", False),
        ("LangChain", r"\blangchain\b", False),
        ("OpenAI API", r"\bopenai\b|\bgpt-?4\b", False),
        ("Anthropic / Claude", r"\banthropic\b|\bclaude\b", False),
    ],
    "ecommerce_and_payments": [
        ("Shopify", r"\bshopify\b", False),
        ("Shopify Plus", r"\bshopify\s+plus\b", False),
        ("Magento / Adobe Commerce", r"\bmagento\b|\badobe\s+commerce\b", False),
        ("WooCommerce", r"\bwoocommerce\b", False),
        ("BigCommerce", r"\bbigcommerce\b", False),
        ("Salesforce Commerce Cloud", r"\bsalesforce\s+commerce\s+cloud\b|\bsfcc\b|\bdemandware\b", False),
        ("commercetools", r"\bcommercetools\b", False),
        ("Stripe", r"\bstripe\b", False),
        ("Adyen", r"\badyen\b", False),
        ("Braintree", r"\bbraintree\b", False),
        ("Klarna", r"\bklarna\b", False),
        ("Chargebee", r"\bchargebee\b", False),
        ("Recurly", r"\brecurly\b", False),
        ("Zuora", r"\bzuora\b", False),
    ],
    "finance_and_erp": [
        ("NetSuite", r"\bnetsuite\b", False),
        ("SAP", r"\bSAP\b", True),
        ("Workday", r"\bWorkday\b", True),
        ("QuickBooks", r"\bquickbooks\b", False),
        ("Xero", r"\bxero\b", False),
        ("Anaplan", r"\banaplan\b", False),
        ("Coupa", r"\bcoupa\b", False),
        ("Rippling", r"\brippling\b", False),
        ("Deel", r"\bdeel\b", False),
    ],
    "design_and_collab": [
        ("Figma", r"\bfigma\b", False),
        ("Linear", r"\blinear\.app\b|\blinear\s+(?:issues?|tracking)\b", False),
        ("Jira", r"\bjira\b", False),
        ("Notion", r"\bnotion\b", False),
        ("Zapier", r"\bzapier\b", False),
        ("Make.com", r"\bmake\.com\b|\bintegromat\b", False),
        ("n8n", r"\bn8n\b", False),
        ("Workato", r"\bworkato\b", False),
        ("Tray.io", r"\btray\.io\b|\btray\.ai\b", False),
    ],
}

# Попередньо скомпільовані regex для максимальної швидкості на великих батчах
COMPILED_TECH_PATTERNS: List[Tuple[str, str, Pattern[str]]] = [
    (
        category,
        tech_name,
        re.compile(pattern, 0 if case_sensitive else re.IGNORECASE),
    )
    for category, items in RAW_TECH_CATALOG.items()
    for tech_name, pattern, case_sensitive in items
]

# Класифікатор відділів (порядок критично важливий: вужчі й точніші ролі йдуть першими)
DEPARTMENT_RULES: List[Tuple[str, Pattern[str]]] = [
    (
        "RevOps",
        re.compile(
            r"\b(?:revops|revenue\s+operations?|sales\s+operations?|marketing\s+operations?|gtm\s+operations?|deal\s+desk|crm\s+(?:admin|manager|specialist)|salesforce\s+admin)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Data & Analytics",
        re.compile(
            r"\b(?:data\s+(?:engineer|scientist|analyst|analytics|platform)|analytics\s+engineer|business\s+intelligence|\bbi\s+(?:analyst|developer|engineer)|web\s+analyst|marketing\s+analyst|machine\s+learning|\bml\s+engineer|\bai\s+(?:engineer|researcher))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Marketing",
        re.compile(
            r"\b(?:marketing|demand\s+gen|performance\s+marketing|paid\s+(?:media|social|search|acquisition|growth)|organic\s+growth|\bseo\b|\bsem\b|\bppc\b|content\s+(?:marketing|strategist|writer)|brand\s+(?:manager|marketing)|communications|\bpr\b|social\s+media|product\s+marketing|lifecycle|email\s+marketing|\bcmo\b|growth\s+(?:marketing|marketer|manager|lead|head|director|vp|strategy|strategist))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Sales / GTM",
        re.compile(
            r"\b(?:sales|account\s+executive|\bae\b|business\s+development|\bbdr\b|\bsdr\b|gtm|go[- ]to[- ]market|partnerships|alliances|enterprise\s+account|solutions?\s+(?:engineer|consultant|architect)|pre[- ]sales|\bcro\b)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Product",
        re.compile(
            r"\b(?:product\s+(?:manager|management|owner|lead|director|operations)|group\s+product|\bcpo\b|technical\s+program\s+manager|\btpm\b|scrum\s+master)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Design",
        re.compile(
            r"\b(?:design(?:er)?|\bux\b|\bui\b|product\s+design|brand\s+design|graphic\s+design|creative\s+director|art\s+director|user\s+research)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Customer Success",
        re.compile(
            r"\b(?:customer\s+(?:success|support|experience|onboarding|activation)|technical\s+support|support\s+engineer|implementation\s+(?:manager|specialist)|account\s+manager|client\s+services)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Security & IT",
        re.compile(
            r"\b(?:security|infosec|appsec|secops|\bciso\b|it\s+(?:support|administrator|manager|engineer)|helpdesk|systems?\s+administrator|compliance\s+engineer|grc)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Engineering",
        re.compile(
            r"\b(?:engineer(?:ing)?|developer|programmer|software|frontend|front[- ]end|backend|back[- ]end|full[- ]?stack|devops|\bsre\b|site\s+reliability|infrastructure|platform|mobile|ios|android|\bqa\b|quality\s+assurance|sdet|architect|embedded|firmware|\bcto\b)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Finance & Legal",
        re.compile(
            r"\b(?:finance|financial|accounting|accountant|controller|fp&a|payroll|tax|audit|treasury|legal|counsel|attorney|paralegal|privacy|dpo|procurement|\bcfo\b)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "HR & People",
        re.compile(
            r"\b(?:people|human\s+resources|\bhr\b|hris|recruiter|recruiting|talent\s+acquisition|sourcer|compensation|benefits|learning\s+&\s+development|\bchro\b|workplace)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Operations",
        re.compile(
            r"\b(?:operations?|chief\s+of\s+staff|strategy|business\s+operations|bizops|supply\s+chain|logistics|fulfillment|executive\s+assistant|office\s+manager|\bcoo\b)\b",
            re.IGNORECASE,
        ),
    ),
]

# Класифікатор рівня (Seniority)
SENIORITY_RULES: List[Tuple[str, Pattern[str]]] = [
    (
        "C-Level",
        re.compile(
            r"(?<!to the )(?<!of the )\b(?:chief\s+(?!of\s+staff)\w+\s+officer|ceo|cto|cmo|cfo|coo|cro|cpo|ciso|cio)\b(?!\s+office\b)",
            re.IGNORECASE,
        ),
    ),
    ("VP", re.compile(r"\b(?:svp|evp|vp|vice\s+president)\b", re.IGNORECASE)),
    ("Head", re.compile(r"\bhead\s+of\b", re.IGNORECASE)),
    ("Director", re.compile(r"\b(?:senior\s+director|director)\b", re.IGNORECASE)),
    ("Lead / Staff / Principal", re.compile(r"\b(?:principal|staff|distinguished|architect|team\s+lead|tech\s+lead|lead)\b", re.IGNORECASE)),
    ("Manager", re.compile(r"\b(?:manager|managing)\b", re.IGNORECASE)),
    ("Senior", re.compile(r"\b(?:senior|sr\.?|iii|iv|level\s*[45])\b", re.IGNORECASE)),
    (
        "Junior / Intern",
        re.compile(
            r"\b(?:junior|jr\.?|intern(?:ship)?|graduate|new\s+grad|working\s+student|werkstudent|entry[- ]level|apprentice|trainee)\b",
            re.IGNORECASE,
        ),
    ),
]

# Формат роботи
WORK_MODE_REMOTE_RE: Pattern[str] = re.compile(
    r"\b(?:remote|work\s+from\s+home|\bwfh\b|distributed|anywhere|telecommute|fully\s+remote)\b",
    re.IGNORECASE,
)
WORK_MODE_HYBRID_RE: Pattern[str] = re.compile(
    r"\b(?:hybrid|flexible\s+location|days?\s+(?:in|per\s+week\s+in)\s+(?:the\s+)?office)\b",
    re.IGNORECASE,
)
WORK_MODE_ONSITE_RE: Pattern[str] = re.compile(
    r"\b(?:on[- ]?site|in[- ]?office|in[- ]?person)\b",
    re.IGNORECASE,
)

# Тригери технологічної міграції / greenfield-впровадження (лише технічний та системний контекст)
INTENT_MIGRATION_RE: Pattern[str] = re.compile(
    r"\b(?:"
    r"migrat(?:e|ing|ion)\s+(?:to|from|our|legacy|cloud|data|crm|erp|platform|infrastructure|warehouse|stack)"
    r"|implement(?:ing|ation)\s+(?:of\s+)?(?:a\s+new\s+)?(?:salesforce|hubspot|snowflake|bigquery|databricks|ga4|sgtm|netsuite|workday|shopify|marketo|crm|erp|cdp|data\s+warehouse)"
    r"|roll(?:ing)?\s+out\s+(?:a\s+new\s+)?(?:crm|erp|platform|tool(?:ing)?|system|stack|salesforce|hubspot|workday|netsuite)"
    r"|(?:build(?:ing)?|architect(?:ing)?|design(?:ing)?)\s+(?:our|the|a)?\s*(?:new\s+|first\s+)?(?:data|analytics|revops|martech|crm|cloud|ml|ai|software|backend|frontend|engineering)\s+(?:stack|platform|pipeline|infrastructure|warehouse|architecture|system)\s+from\s+scratch"
    r"|greenfield\s+(?:project|build|implementation|architecture|platform|system|engineering|migration)"
    r"|0[- ]to[- ]1\s+(?:product|platform|engineering|infrastructure|data|analytics|revops|build)"
    r")\b",
    re.IGNORECASE,
)
