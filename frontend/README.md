# AgentGate Frontend

React + TypeScript + Vite frontend for the AgentGate autonomous SWE agent system. Communicates with the FastAPI backend via REST API and Server-Sent Events (SSE) for real-time run monitoring.

## Features

- **React 19** with TypeScript for type-safe UI development
- **Vite** for fast dev server and production builds
- **Tailwind CSS v4** for utility-first styling
- **lucide-react** for iconography
- **fetch-event-source** for SSE connections with custom headers (replaces native `EventSource`)
- **OXLint** for fast Rust-based linting

## Security Measures

- **X-Access-Code Header**: Sent on every API call; stored in `sessionStorage` (clears on tab close).
- **GitHub PAT in sessionStorage**: Personal Access Token stored in `sessionStorage` (not `localStorage`); cleared on tab close and on run completion, rejection, or failure.
- **Only Run ID in localStorage**: `agentgate_active_thread` is the only value persisted to `localStorage`.
- **Content Security Policy**: CSP headers configured in `vercel.json` restricting script, style, font, image, and connect sources.
- **No `dangerouslySetInnerHTML`**: Issue text, diffs, and logs render as text; React escapes by default.

## Configuration

### Environment Variables

- `VITE_API_URL`: Backend API URL (defaults to empty, uses Vite dev proxy or relative path)

### Vercel Deployment

`vercel.json` configures:
- SPA rewrites to `index.html`
- Security headers: CSP, X-Content-Type-Options, Referrer-Policy, X-Frame-Options: DENY

## Project Structure

```
frontend/
├── README.md
├── package.json
├── pnpm-lock.yaml
├── vercel.json              # Vercel deployment config + security headers
├── vite.config.ts           # Vite configuration
├── tsconfig.json            # TypeScript configuration
├── index.html               # HTML entry point (loads Google Fonts)
├── public/
│   ├── icons.svg
│   └── favicon.svg
├── src/
│   ├── main.tsx             # React entry point
│   ├── App.tsx              # App shell, screen routing, SSE listener, HITL handlers
│   ├── index.css            # Tailwind CSS imports
│   ├── types/               # TypeScript type definitions
│   ├── services/
│   │   └── api.ts           # API client (createRun, getRunState, resumeRun, subscribeToRunEvents)
│   ├── components/
│   │   ├── TopAppBar.tsx
│   │   ├── LeftNavRail.tsx
│   │   ├── PipelineStepTracker.tsx
│   │   ├── GitHubSecretModal.tsx
│   │   └── screens/
│   │       ├── SetupScreen.tsx          # Access code field, GitHub issue input
│   │       ├── LiveSandboxScreen.tsx
│   │       ├── ApprovalGateScreen.tsx
│   │       ├── FinishedScreen.tsx
│   │       └── PoliciesScreen.tsx
│   └── utils/
│       └── terminology.ts
```

## Quick Start

### 1. Install Dependencies

```bash
pnpm install
# or
npm install
```

### 2. Development

```bash
pnpm dev
# or
npm run dev
```

### 3. Build

```bash
pnpm build
# or
npm run build
```

### 4. Lint

```bash
pnpm lint
# or
npm run lint
```

### 5. Preview Production Build

```bash
pnpm preview
# or
npm run preview
```

## Tech Stack

- **React 19** — UI framework
- **TypeScript** — Type safety
- **Vite 8** — Build tool and dev server
- **Tailwind CSS v4** — Styling
- **lucide-react** — Icons
- **@microsoft/fetch-event-source** — SSE client with custom headers
- **OXLint** — Linting
- **pnpm** — Package manager