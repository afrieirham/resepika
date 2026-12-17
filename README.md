# Resepika

Koleksi resepi daripada akaun Instagram [@khairulaming](https://instagram.com/khairulaming), dipaparkan dalam laman statik yang pantas.

## Tech Stack

- [Next.js 16](https://nextjs.org/) (Pages Router, static export)
- [React 19](https://react.dev/)
- [TypeScript 6](https://www.typescriptlang.org/)
- [Tailwind CSS 4](https://tailwindcss.com/)
- ESLint 10 with `eslint-config-next`

## Requirements

- Node.js `^20.19.0 || ^22.13.0 || >=24.0.0`
- [pnpm](https://pnpm.io/) `12.29.0` (pinned via `packageManager` in `package.json`)

This project uses **pnpm** and commits `pnpm-lock.yaml`. Do not use bun or npm to install dependencies.

## Getting Started

Install dependencies from the frozen lockfile:

```bash
pnpm install --frozen-lockfile
```

Run the development server on [http://localhost:3000](http://localhost:3000):

```bash
pnpm dev
```

## Scripts

```bash
pnpm dev         # start Next.js dev server
pnpm build       # production build and static export to out/
pnpm start       # serve the exported out/ directory
pnpm lint        # run ESLint
pnpm typecheck   # run TypeScript checks (tsc --noEmit)
pnpm format      # format files with Prettier
```

The app is configured with `output: "export"` in `next.config.mjs`, so `pnpm build` writes the deployable static site to `out/`.

## Optional Environment Variables

- `NEXT_PUBLIC_UMAMI_WEBSITE_ID` — Umami analytics website ID injected in `src/pages/_document.tsx`.
