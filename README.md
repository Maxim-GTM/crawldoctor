# 🕷️ CrawlDoctor - AI Crawler Tracking System

A comprehensive system for tracking and analyzing AI crawler visits to your website. CrawlDoctor specializes in detecting visits from AI crawlers like ChatGPT, Claude, Perplexity, and Google AI Studio that traditional analytics miss.

## 🌟 Features

### Core Tracking
- **🤖 AI Crawler Detection**: Advanced detection of AI crawlers using user agent patterns and behavioral analysis
- **📊 Real-time Analytics**: Live tracking dashboard with real-time updates
- **🌍 Geographic Tracking**: IP-based location detection with country/city mapping
- **📱 Multiple Tracking Methods**: Pixel tracking, beacon API, and resource-based tracking

### Advanced Analytics
- **📈 Time Series Analysis**: Track crawler activity over time with detailed charts
- **🔍 Crawler Comparison**: Compare different AI crawlers side-by-side
- **📋 Detailed Reports**: Export data in CSV/JSON formats
- **⚡ Real-time Dashboard**: Live monitoring with auto-refresh capabilities

### Security & Performance
- **🔒 Single Sign-On**: Dashboard sign-in through the GTM Hub, with role-based permissions
- **⚡ Rate Limiting**: Redis-based rate limiting to prevent abuse
- **🛡️ Input Validation**: Comprehensive validation and sanitization
- **🚀 High Performance**: Async FastAPI backend with optimized database queries

### Deployment Ready
- **🐳 Docker Support**: Complete containerization with multi-stage builds
- **📊 Health Checks**: Built-in health monitoring and metrics
- **🔧 Environment Management**: Comprehensive configuration system

## 🏗️ Architecture

```
┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
│   Website with  │    │   Blog/Static   │    │   Any Web Page  │
│   Tracking Code │    │   Site + Pixel  │    │   + SDK/Beacon  │
└─────────────────┘    └─────────────────┘    └─────────────────┘
         │                       │                       │
         └───────────────────────┼───────────────────────┘
                                 │
                    ┌─────────────────┐
                    │   FastAPI       │
                    │   Tracking API  │
                    │   + Dashboard   │
                    └─────────────────┘
                                 │
         ┌───────────────────────┼───────────────────────┐
         │                       │                       │
┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
│   PostgreSQL    │    │     Redis       │    │   React         │
│   (Analytics    │    │   (Rate Limit   │    │   Dashboard     │
│    Storage)     │    │    & Cache)     │    │   (Protected)   │
└─────────────────┘    └─────────────────┘    └─────────────────┘
```

## 🚀 Quick Start

### Option 1: Docker Compose (Recommended)

1. **Clone the repository**:
   ```bash
   git clone <repository-url>
   cd GEO-CrawlDoctor
   ```

2. **Start the services**:
   ```bash
   docker-compose up -d
   ```

3. **Access the dashboard**:
   - Open http://localhost:8000
   - Sign-in goes through the GTM Hub (see [Sign-in](#sign-in-gtm-hub-single-sign-on)); for local
     development set `HUB_SSO_DISABLED=true` to skip it

### Option 2: Production (AWS)

Pushes to `main` build the image in GitHub Actions and deploy it to `gtm-apps-1` (see
`.github/workflows/deploy.yml` and `deploy/compose.yml`).

### Option 3: Local Development

1. **Install dependencies**:
   ```bash
   # Backend
   pip3 install -r requirements.txt
   
   # Frontend
   cd frontend && npm install
   ```

2. **Set up environment**:
   ```bash
   cp env.example .env
   # Edit .env with your configuration; for local development add HUB_SSO_DISABLED=true
   ```
   Leave `VITE_API_URL` unset so `npm run dev` proxies `/api` to the backend on the same origin
   (the hub sign-in exchange refuses cross-origin requests). The proxy targets `http://localhost:8000`;
   set `CRAWLDOCTOR_DEV_BACKEND` to point it elsewhere.

3. **Start services**:
   ```bash
   # Backend
   uvicorn app.main:app --reload
   
   # Frontend (in another terminal), on http://localhost:5173
   cd frontend && npm run dev
   ```

## 📊 Adding Tracking to Your Website

### JavaScript Tracker (Required)
```html
<!-- JS-only tracking with full event capture -->
<script src="https://your-domain.com/track/js?tid=your-tracking-id"></script>
```

### Leads the tracker missed (from maxdar)

The tracker loads through Google Tag Manager, which ad and privacy blockers stop: their browsers send
CrawlDoctor nothing, not even a page view. Between 2026-10-12 and 2026-11-02 it recorded 68 of the
121 demo and enterprise requests. A test submission from a browser without a blocker on 2026-11-02
was recorded within a second, so the gap is the blockers, not the pipeline.

maxdar (the GTM team's Neon project) receives every submission of those forms. With
`CRAWLDOCTOR_MAXDAR_DATABASE_URL` set (a read-only connection string to maxdar), the background job
`sync_maxdar_leads` reads its `events` table every 5 minutes:

- Only "Bifrost Demos" (form page `/book-a-demo`) and "Enterprise License Requests" (`/enterprise`)
  that maxdar doesn't mark as junk are read.
- A submission the tracker recorded (a form fill with the same email within 30 minutes) is left
  alone.
- Any other is stored as a `form_submit` with `tracking_method: "server"` at maxdar's `created_at`.
  It goes on the visitor of an existing lead with that email, or on a new visitor made from the
  email (`lead-…`, so a blocked person's later requests join the same lead). It then becomes a lead
  like any other.
- Copied leads have no pages, visits or source, since the visitor was never tracked. Their
  "Captured on" is the form's usual page.
- Until it has read maxdar once (the first sweep after the URL is set, whenever that is), it reads
  back `CRAWLDOCTOR_SUMMARY_BACKFILL_DAYS` (30), so last month's missed leads appear too. After
  that it keeps its own cursor (`sync_maxdar_leads:read_until` in `background_job_state`). Each
  maxdar row is copied once, keyed by its id.

## 🤖 Detected AI Crawlers

CrawlDoctor automatically detects and classifies these AI crawlers:

- **🧠 OpenAI**: ChatGPT, GPTBot, OpenAI crawlers
- **🎭 Anthropic**: Claude, ClaudeBot, Anthropic crawlers  
- **🔍 Perplexity**: PerplexityBot, pplx-ai crawlers
- **🏢 Google AI**: Bard, Gemini, Google-Extended
- **🚀 Microsoft**: Copilot, EdgeGPT, Bing AI
- **📱 Meta AI**: Meta-ExternalAgent, FacebookBot-AI
- **🤗 Hugging Face**: Various ML model crawlers
- **🔬 Research Bots**: Academic and research crawlers

## 🔧 Configuration

### Environment Variables

Key configuration options (see `env.example` for complete list):

```bash
# Database
CRAWLDOCTOR_DATABASE_URL="postgresql://user:pass@host:5432/db"

# Security
CRAWLDOCTOR_SECRET_KEY="your-secret-key"
CRAWLDOCTOR_ADMIN_PASSWORD="secure-password"

# Rate Limiting
CRAWLDOCTOR_RATE_LIMIT_REQUESTS=1000
CRAWLDOCTOR_RATE_LIMIT_WINDOW=60

# CORS
CRAWLDOCTOR_CORS_ORIGINS='["https://yourdomain.com"]'
```

### Sign-in (GTM Hub single sign-on)

People sign in to the dashboard through the GTM Hub (https://hub.agitracker.io); CrawlDoctor has no
login page of its own. On every page load the dashboard calls `GET /api/v1/auth/hub`, which asks the
hub (`{HUB_URL}/api/sso/verify?app=crawldoctor`, forwarding only the `better-auth.` cookies) whether
this browser may use CrawlDoctor:

- **Allowed**: the local user is found or created by email (hub admins are CrawlDoctor admins; the role
  is re-synced on every sign-in) and the usual access token is returned.
- **Not signed in**: the browser goes to the hub login page and comes back afterwards.
- **No access**: the browser goes to the hub's no-access page.
- **Hub unreachable**: the dashboard shows "Sign-in service unavailable" (it fails closed).

Every `*.agitracker.io` site receives the hub cookie, so the exchange refuses browser requests whose
`Sec-Fetch-Site` is `same-site` or `cross-site`: only CrawlDoctor's own pages can get a token.
"Sign out" goes to the hub's sign-out page. It and the signed-in user at the foot of the sidebar show
only when CrawlDoctor is opened on its own; inside the hub, the hub's sidebar has them.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HUB_URL` | `https://hub.agitracker.io` | GTM Hub base URL |
| `HUB_INTERNAL_URL` | `HUB_URL` | Base URL for the server-side access checks only. On gtm-apps-1: `http://hub:3000`, the hub's container on the shared `gtm` network, so the check doesn't go out through Cloudflare |
| `HUB_SERVICE_TOKEN` | none | The hub's `SSO_SERVICE_TOKEN`: lets CrawlDoctor ask the hub whether the owner of a personal API key still has access. Without it every `X-API-Key` request answers 503; everything else works |
| `APP_PUBLIC_URL` | `https://crawldoctor.agitracker.io` | Where the hub sends people back after sign-in |
| `HUB_APP_SLUG` | `crawldoctor` | This app's slug in the hub |
| `HUB_SSO_DISABLED` | `false` | Local development only: skip the hub; everyone is `dev@localhost` (admin) |
| `CRAWLDOCTOR_ALLOW_PASSWORD_LOGIN` | `false` | Break-glass: re-enable `POST /api/v1/auth/login` and `PUT /api/v1/auth/password` |

The first six have no `CRAWLDOCTOR_` prefix. No variables were removed: `CRAWLDOCTOR_ADMIN_*` still
bootstrap the local `admin` account, which can only sign in while `CRAWLDOCTOR_ALLOW_PASSWORD_LOGIN=true`
(set a strong `CRAWLDOCTOR_ADMIN_PASSWORD` before turning it on). Unchanged: the public `/track/*`
endpoints and their CORS, `/health`, `/test/*` and export API keys (`X-Export-API-Key`, for machines: they
belong to nobody and the hub is not asked).

#### Personal API keys (`X-API-Key`)

A key works only while its owner may use CrawlDoctor in the hub. The server asks the hub
(`GET /api/sso/member`, with `HUB_SERVICE_TOKEN`) by the hub user id stored in `users.hub_user_id` at
sign-in:

| Answer to the request | When |
| --- | --- |
| `403`, with the reason | The owner was removed or blocked, lost access, or CrawlDoctor is paused in the hub. Takes effect within a minute (a yes is cached for 60 seconds, a no for 10) |
| `403`, asking the owner to sign in once | No hub user id is stored yet: they haven't opened CrawlDoctor since this check was added (December 2026). Opening it once makes the same key work again. Local accounts that never sign in through the hub can't use a key |
| `503` | The hub can't be reached or gives no usable answer, and it hasn't said yes in the last 5 minutes. Within those 5 minutes the key keeps working, so a hub restart doesn't break a running export |
| `401` | Unknown key |

If someone is removed from the hub and their address later gets a new hub account, the old key is replaced
at that account's first sign-in: make a new one with `POST /api/v1/auth/api-key/regenerate`.

### Custom Crawler Patterns

Add custom crawler detection patterns via the admin panel:

```python
# Example: Custom crawler pattern
{
    "crawler_name": "Custom-AI-Bot",
    "pattern": r"CustomBot\/\d+\.\d+",
    "description": "Custom AI crawler",
    "confidence_score": 0.9
}
```

## 🧠 Claude through the GTM Hub (MCP)

Claude Code reaches CrawlDoctor through the GTM Hub's MCP server (`https://hub.agitracker.io/mcp`, Google
sign-in there). For each call the hub signs a 60-second pass for one member and this dashboard (slug
`crawldoctor`) and relays the call to `POST /api/mcp` here; Claude sees the tools as `crawl_<tool>`.

- **The pass is the sign-in.** `app/hub_mcp/gtm_mcp.py` is the hub's Python kit (`kit/python/gtm_mcp.py`
  in Maxim-GTM/gtm-hub), copied unchanged: change it there first. It checks the pass with the hub's public
  keys (`{HUB_INTERNAL_URL or HUB_URL}/api/auth/jwks`), so no secret is shared. Personal API keys and
  dashboard tokens are refused at `/api/mcp`.
- **The same functions and checks as the screens.** Every tool calls what the API routes call
  (`app/api/analytics.py`, `app/api/admin.py`). Admin-only stays admin-only, by the hub member's role.
  Funnels are each member's own, as on the Funnels screen; a member's first funnel change through
  Claude creates their CrawlDoctor account the way their first hub sign-in would.
- **Levels** (the hub enforces them per member): everything reads except `edit_funnel` (change) and
  `maintenance` (delete for rebuilding summaries, outside for IP look-ups, read with `dryRun`). The hub
  holds the last two for a preview (`dryRun: true`) and the person's yes.
- **Asking first.** A report without a period answers with the question and its options instead of
  guessing (the screens start on different periods). `ask_first` gives the questions for a report, a funnel,
  a funnel change or maintenance; `edit_funnel` saves nothing until the call says who decided (`decidedBy`).
- **People.** Lists (leads, people, journeys, funnel people, AI-referred leads, live events) mask names
  (initials) and emails (first letter and domain) and leave out form answers and URL parameters.
  `get_visitor` shows one person in full, as the screens do; sessions never show the IP address.
  Lists are paged (at most 100 rows a call) and say whether there are more.
- **Exports** are a download link the export tool signs (`/api/mcp/export/<link>`): the screens' CSV,
  for the member who asked, for `CRAWLDOCTOR_MCP_EXPORT_LINK_MINUTES` (15). Each download asks the hub
  again whether that member still has access (as personal API keys do, so it needs `HUB_SERVICE_TOKEN`).
  The link is kept out of the app's and nginx's logs; a dead one answers 410 with what to do.

### Kept apart from website tracking

Tracking (`/track/*`) runs on each app worker's event loop with the async engine. Claude's calls never
do: each runs in a worker thread, at most `CRAWLDOCTOR_MCP_MAX_CONCURRENT_CALLS` (2) at once per worker,
on a connection pool of its own (that many plus one, for an export). A call that can't start within
`CRAWLDOCTOR_MCP_QUEUE_SECONDS` (15) answers "busy, try again in a minute". Every transaction sets its own
`statement_timeout` (`CRAWLDOCTOR_MCP_STATEMENT_TIMEOUT_MS`, 15000) and `lock_timeout` with `SET LOCAL`,
which holds through Neon's transaction-mode pooler, and reads run `READ ONLY`. nginx gives `/api/mcp` a
120-second read timeout (a turn plus its queries can pass the 60 seconds `/api/` allows).

The dashboard's own report routes are `async def` routes that query the database synchronously, so they
run on the event loop the tracker shares. Measured with one worker (all traffic on one event loop) on a
local synthetic database shaped like production (130k page views, 390k events and 100k sessions over 30
days), tracker events at 20 a second, reports over 30 days back to back:

| Reports run through | At once | Each report took | Tracker p50 | p95 | p99 | `/health` p95 |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| (none) | 0 | | 13 ms | 18 ms | 2.0 s | 1.4 ms |
| Claude (MCP) | 4 | 0.3 s (918 done) | 10 ms | 22 ms | 2.0 s | 2.2 ms |
| Claude (MCP) | 8 | 0.6 s (939 done) | 10 ms | 64 ms | 2.0 s | 2.2 ms |
| The dashboard's routes | 4 | 0.6 s (1,616 done) | 8.1 s | 11.6 s | 13.2 s | 6.3 s |
| **Each report query 1 s slower** | | | | | | |
| (none) | 0 | | 13 ms | 374 ms | 1.2 s | 1.7 ms |
| Claude (MCP) | 4 | 13 s (23 done) | 13 ms | 336 ms | 1.2 s | 1.5 ms |
| Claude (MCP) | 8 | 15 s (30 done, 6 answered busy) | 12 ms | 487 ms | 1.3 s | 1.6 ms |
| The dashboard's routes | 4 | 20 s (69 done) | every request timed out (30 s) | | | timed out |

The second half holds every query of the dashboard's and Claude's engines 1 s longer (the tracker's engine
is left alone), standing in for slow production queries. `/health` touches no database, so it shows whether
the event loop is free. The p99 of 1-2 s is there with no reports too: the local database, not the loop.

### What each screen does, and the tool that does it

| Screen | Action | Tool |
| --- | --- | --- |
| Overview | Tiles with the change on the period before, traffic mix, top sources and campaigns, daily trend | `overview` |
| Overview | Top pages card · Funnels card | `top_pages` · `funnels` |
| Overview | Export visits / events as CSV | `export` (`kind: visits / events`) |
| Overview | Rebuild summaries (30 days) | `maintenance` (`rebuild_summaries`, admins, held) |
| Overview | Delete all data | None, on purpose: the hub plan lists it under "no tool exists". An admin does it on the screen |
| Overview | Recent activity (each page view) | `list_activity` (sessions or events) and `get_visitor`; page views by page are `top_pages`. A per-page-view list adds nothing Claude can't get from those |
| Live events | The newest events | `list_activity` (`view: events`). The live stream (SSE) isn't a tool: a call returns once |
| Sessions | List · open one | `list_activity` (`view: sessions`) · `get_visitor` (a session ID) |
| Users | List · open one | `list_activity` (`view: people`) · `get_visitor` (a client ID) |
| Pages | Top pages, filters | `top_pages` |
| Channels · AI referrals · Companies | The reports | `channels` · `ai_referrals` · `companies` |
| Funnels | Stages, timing, who reached or dropped off at a step | `funnels` |
| Funnels | Edit funnels (add, change, remove) | `edit_funnel` (asks first; one funnel per call) |
| Journeys | List, filters, sort · timeline · export | `list_journeys` · `get_visitor` · `export` |
| Leads | List, search · lead detail · export | `list_leads` · `get_visitor` · `export` |
| Tracking health | Sites and tracking IDs | `tracking_health` |
| Install tracking | The snippet | None: a fixed script tag, nothing to read or change |
| Search (⌘K) | Find a person, session or page | None: `list_leads` / `list_activity` (`q`) and `top_pages` (`path`) find the same |
| Filters | Value suggestions | None: the tools take the values; `ask_first` offers the real goal pages for a funnel |
| Sign-in, API keys | | None, on purpose: the hub signs Claude in |
| (API only) | Look up visitor IPs (`/admin/enrich-ips`) | `maintenance` (`enrich_ips`, admins, held). Runs in the background: the route's inline loop takes minutes |
| (API only) | Location backfills, admin stats, users, recent activity | None: no screen uses them |

### Tests

`tests/test_hub_mcp.py` calls the server as the hub does (signed passes, JSON-RPC) on in-memory SQLite:
levels, the tool list's size (under 25 KB, instructions under 3,800 characters), questions instead of
defaults, masking, paging, funnel edits, admin checks, export links, and the slot limit. The hub's monitor
lists the tools every 5 minutes as a system identity no one signs in as: that works without the member in
our tables and uses no database connection. Only the exact path `/api/mcp` (POST, GET, DELETE) takes a pass
instead of the dashboard's sign-in; `/api/mcpx`, `/api/mcp/<anything>` and the dashboard's own API don't. With
`CRAWLDOCTOR_TEST_PG_URL` set to a migrated Postgres database it also checks read-only transactions,
statement timeouts, funnel counts against the screen's function and a person in full.

## 📈 API Usage

### Authentication
```bash
# Use your personal API key (works while you have access in the GTM Hub)
curl -H "X-API-Key: your-api-key" \
     "https://your-domain.com/api/v1/analytics/summary"

# Break-glass only (CRAWLDOCTOR_ALLOW_PASSWORD_LOGIN=true): get an access token with a password
curl -X POST "https://your-domain.com/api/v1/auth/login" \
     -H "Content-Type: application/json" \
     -d '{"username": "admin", "password": "your-admin-password"}'
```

### Analytics API
```bash
# Get summary statistics
curl -H "Authorization: Bearer TOKEN" \
     "https://your-domain.com/api/v1/analytics/summary"

# Get real-time data
curl -H "Authorization: Bearer TOKEN" \
     "https://your-domain.com/api/v1/analytics/realtime"

# Export data
curl -H "Authorization: Bearer TOKEN" \
     "https://your-domain.com/api/v1/analytics/export?format=csv"
```

## 🛠️ Development

### Project Structure
```
GEO-CrawlDoctor/
├── app/                    # FastAPI backend
│   ├── api/               # API routes
│   ├── models/            # Database models
│   ├── services/          # Business logic
│   └── utils/             # Utilities
├── frontend/              # Dashboard: Vite, React, Tailwind v4 and shadcn/ui (Base UI),
│   ├── src/               #   the same kit and theme as the GTM Hub's other dashboards
│   │   ├── components/    # App shell, shared parts; ui/ is the shadcn kit
│   │   ├── pages/         # One file per page
│   │   ├── lib/           # API client, auth, formatting, navigation
│   │   └── hooks/         # Date range in the URL, debounce, mobile check
├── docker-compose.yml     # Local development
├── deploy/compose.yml     # Production compose file (AWS)
└── Dockerfile            # Production container
```

### Running Tests
```bash
# Backend tests
python3 -m pytest

# Frontend tests
cd frontend && npm test
```

### Database Migrations
```bash
# Create migration
alembic revision --autogenerate -m "description"

# Run migrations
alembic upgrade head
```

Commit every migration before it touches a shared database. The container runs
`alembic upgrade head` on start (`docker-entrypoint-single.sh`):

- a failed upgrade stops the container, so the deploy rolls back to the previous image;
- if the database is stamped with a revision that is not in `alembic/versions` (a migration that
  was applied from a local checkout and never committed), the container logs an ERROR, skips all
  migrations and starts anyway. Nothing deletes or rewrites `alembic_version` automatically. To
  fix it, either commit the missing migration file, or on a copy of the database (a Neon branch)
  run `alembic stamp --purge <head revision>` then `alembic check` to diff the schema against the
  models; once they match, run the same stamp on the real database.

## 🔐 Security Considerations

### Data Privacy
- Only tracks AI crawlers, not human visitors
- IP addresses can be anonymized for GDPR compliance
- No personal data collection from crawlers
- Configurable data retention policies

### Production Security
- Change default admin credentials
- Use strong secret keys
- Enable HTTPS/TLS
- Configure CORS properly
- Set up rate limiting
- Regular security updates

## 📊 Monitoring & Maintenance

### Health Checks
- `/health` - Application health
- `/metrics` - Prometheus metrics
- Database connection monitoring
- Redis connectivity checks

### Maintenance Tasks
```bash
# Cleanup old data
curl -X POST -H "Authorization: Bearer TOKEN" \
     "https://your-domain.com/api/v1/admin/cleanup?retention_days=365"

# View system stats
curl -H "Authorization: Bearer TOKEN" \
     "https://your-domain.com/api/v1/admin/stats"
```

## 🤝 Contributing

1. Fork the repository
2. Create a feature branch: `git checkout -b feature/amazing-feature`
3. Commit your changes: `git commit -m 'Add amazing feature'`
4. Push to the branch: `git push origin feature/amazing-feature`
5. Open a Pull Request

## 📝 License

This project is licensed under the MIT License - see the LICENSE file for details.

## 🆘 Support

- **Documentation**: Check the `/embed` page in your dashboard
- **API Docs**: Visit `/docs` (in debug mode)
- **Health Status**: Monitor `/health` endpoint
- **Issues**: Report bugs via GitHub issues

## 🔮 Roadmap

- [ ] **Enhanced Geographic Analytics**: Detailed country/city reports
- [ ] **Alert System**: Email/Slack notifications for unusual activity
- [ ] **Advanced Filtering**: Custom date ranges and complex filters
- [ ] **Webhook Support**: Real-time event notifications
- [ ] **Multi-tenant Support**: Multiple websites per instance
- [ ] **Machine Learning**: Behavioral analysis for better detection
- [ ] **Mobile App**: iOS/Android dashboard apps

---

**Built with ❤️ for monitoring AI crawler activity**

Track what traditional analytics miss with CrawlDoctor's specialized AI crawler detection system.
