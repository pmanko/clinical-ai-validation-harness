# Project status dashboard

An overview and searchable browser for the maintained inventories in `specs/artifacts/project-status/`. Uses the existing site's React, Vite and Markdown dependencies. This is a separate build from the public documentation site; adding inventory records does not add them to GitHub Pages.

Private dashboard: <https://openclinai-project-status.piotr-mankowsk486268.chatgpt.site>

From `site/`:

```sh
npm ci
npm run status:dev
npm run status:test
npm run status:build
```

The preview prints its local address. The production dashboard is in `status/dist/`. Its data is included at build time; there is no database, runtime GitHub connection, or background synchronization.

Update the existing inventory JSON for facts, `dashboard.json` for the curated overview and navigation groups, and the maintenance guide for the update workflow. Rebuild to refresh the browser view. The full dated report remains an immutable historical snapshot. The Merge review page is a separate dated review, also linked from current PR and Spark effort details. Filters, searches and open details are encoded in the URL so individual views can be bookmarked. Export downloads only the currently filtered records.

The private Sites project is recorded in `.openai/hosting.json`. To publish, use the Sites hosting workflow with the validated build and an isolated source snapshot containing this directory, `site/package.json`, `site/package-lock.json`, `site/tsconfig.json`, and the referenced inventory/report files. Keep the original relative paths. Include the root hosting manifest with `static.directory` set to `dist`, and copy this dashboard's built `dist` there. Exclude dependencies, local runtime evidence and unrelated repository code. This deployment snapshot is an output; the harness repository remains the editable source.

Five focused automated tests cover PR counts/conflicts, combined filters and exact numeric search, effort-to-PR joins, reference routing, and Catalyst project associations. Browser checks cover the overview, filters, empty results, detail/reload/keyboard close, report navigation, and desktop/phone layouts. These checks validate this dashboard only, not the products represented in its inventory.
