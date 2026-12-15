# Settings

Most of the settings are loaded through environment variables.

Other settings may be set using a [custom settings module](XX-custom-settings.md).

> The exposed settings are not guaranteed to be stable. We may change them at any time.
> We will try to avoid breaking changes, but we may not be able to avoid them.

## Settings reference

### Database settings (_required_)

- `POSTGRES_DB`
- `POSTGRES_USER`
- `POSTGRES_PASSWORD`
- `POSTGRES_HOST`
- `POSTGRES_PORT`

### Redis settings (_required_)

- `REDIS_HOST`
- `REDIS_PORT`

Redis DBs:

- `0` for default
- `1` for sessions
- `2` for cache
- `10` for celery

## FireFighter settings

- [`BASE_URL`][firefighter.firefighter.settings.settings_utils.BASE_URL]
- [`FF_ROLE_REMINDER_MIN_DAYS_INTERVAL`][firefighter.firefighter.settings.components.common.FF_ROLE_REMINDER_MIN_DAYS_INTERVAL]
- [`FF_USER_ID_HEADER`][firefighter.firefighter.settings.components.common.FF_USER_ID_HEADER]
- [`FF_OVERRIDE_MENUS_CREATION`][firefighter.firefighter.settings.components.common.FF_OVERRIDE_MENUS_CREATION]
- [`FF_DEBUG_ERROR_PAGES`][firefighter.firefighter.settings.components.common.FF_DEBUG_ERROR_PAGES]
- [`FF_DEBUG_ERROR_PAGES`][firefighter.firefighter.settings.components.common.FF_DEBUG_ERROR_PAGES]
- [`FF_SKIP_SECRET_KEY_CHECK`][firefighter.firefighter.settings.components.common.FF_SKIP_SECRET_KEY_CHECK]
- [`FF_EXPOSE_API_DOCS`][firefighter.firefighter.settings.components.common.FF_EXPOSE_API_DOCS]
- `PLAUSIBLE_DOMAIN`
- `PLAUSIBLE_SCRIPT_URL`

## SSO OIDC settings

See [django-oauth2-codeflow](https://gitlab.com/systra/qeto/lib/django-oauth2-authcodeflow#full-configuration) documentation for more details.

- `OIDC_OP_DISCOVERY_DOCUMENT_URL`: url to the well-known OIDC discovery document
- `OIDC_UNUSABLE_PASSWORD`: default: `False`
- `OIDC_RP_USE_PKCE`: default: `False`
- `OIDC_RP_CLIENT_ID`: _required_
- `OIDC_RP_CLIENT_SECRET`: _required_
- `OIDC_TIMEOUT`: timeout in seconds for OIDC requests (default: 15s)

## Debug settings

`DEBUG_TOOLBAR`

## Slack integration

### Required settings

- [`SLACK_BOT_TOKEN`][firefighter.firefighter.settings.components.slack.SLACK_BOT_TOKEN]
- [`SLACK_SIGNING_SECRET`][firefighter.firefighter.settings.components.slack.SLACK_SIGNING_SECRET]
- [`SLACK_INCIDENT_COMMAND`][firefighter.firefighter.settings.components.slack.SLACK_INCIDENT_COMMAND]: default: `/incident`

### Optional settings

- [`SLACK_POSTMORTEM_HELP_URL`][firefighter.firefighter.settings.components.slack.SLACK_POSTMORTEM_HELP_URL]
- [`SLACK_INCIDENT_COMMAND_ALIASES`][firefighter.firefighter.settings.components.slack.SLACK_INCIDENT_COMMAND_ALIASES]: default: ``
- [`SLACK_INCIDENT_HELP_GUIDE_URL`][firefighter.firefighter.settings.components.slack.SLACK_INCIDENT_HELP_GUIDE_URL]
- [`SLACK_SEVERITY_HELP_GUIDE_URL`][firefighter.firefighter.settings.components.slack.SLACK_SEVERITY_HELP_GUIDE_URL]
- [`SLACK_EMERGENCY_COMMUNICATION_GUIDE_URL`][firefighter.firefighter.settings.components.slack.SLACK_EMERGENCY_COMMUNICATION_GUIDE_URL]
- [`SLACK_ROLES_GUIDE_URL`][firefighter.firefighter.settings.components.slack.SLACK_ROLES_GUIDE_URL]
- [`SLACK_AI_GUIDELINES_URL`][firefighter.firefighter.settings.components.slack.SLACK_AI_GUIDELINES_URL]
- [`SLACK_EMERGENCY_USERGROUP_ID`][firefighter.firefighter.settings.components.slack.SLACK_EMERGENCY_USERGROUP_ID]
- [`SLACK_APP_EMOJI`][firefighter.firefighter.settings.components.slack.SLACK_APP_EMOJI]
- [`FF_SLACK_SKIP_CHECKS`][firefighter.firefighter.settings.components.slack.FF_SLACK_SKIP_CHECKS]

### Dust AI integration (optional)

- [`ENABLE_DUST`][firefighter.firefighter.settings.components.slack.ENABLE_DUST]: set to `True` to show the "Generate post-mortem with Dust" button in Jira post-mortem Slack messages.
- [`DUST_SLACK_BOT_NAME`][firefighter.firefighter.settings.components.slack.DUST_SLACK_BOT_NAME]: Slack display name of the Dust app (default: `dust`). Used to resolve its user ID at runtime, to invite it to the incident channel so it can answer there.
- [`DUST_WEBHOOK_URL`][firefighter.firefighter.settings.components.slack.DUST_WEBHOOK_URL]: the Dust webhook that triggers the post-mortem agent. Required for the button to do anything.
- [`DUST_WEBHOOK_SECRET`][firefighter.firefighter.settings.components.slack.DUST_WEBHOOK_SECRET]: the shared secret configured on that webhook. The payload is signed with HMAC-SHA256 and sent as `signature: sha256=<hex>`. Without both URL and secret the trigger is skipped rather than issuing a call the webhook would reject.

## Confluence integration

- [`ENABLE_CONFLUENCE`][firefighter.firefighter.settings.components.confluence.ENABLE_CONFLUENCE]: default: `False`. Installs the Confluence app. Each feature of the app then has its own switch:
    - [`ENABLE_CONFLUENCE_POSTMORTEM`][firefighter.firefighter.settings.components.confluence.ENABLE_CONFLUENCE_POSTMORTEM]: create post-mortems on Confluence, and require one to close a P1/P2 incident in production.
    - [`ENABLE_CONFLUENCE_RUNBOOKS`][firefighter.firefighter.settings.components.confluence.ENABLE_CONFLUENCE_RUNBOOKS]: serve the runbooks page and API, and sync runbooks from Confluence.

    Both feature switches default to the value of `ENABLE_CONFLUENCE`, so enabling the app alone enables both features. With `ENABLE_CONFLUENCE=False`, both are always `False`, even when set to `True`.

!!! note
    Confluence post-mortems that already exist stay visible (Slack messages, incident page, API) as long as the app is installed, even with `ENABLE_CONFLUENCE_POSTMORTEM=False`. To keep runbooks while post-mortems are written on Jira, set `ENABLE_CONFLUENCE=True`, `ENABLE_CONFLUENCE_POSTMORTEM=False` and `ENABLE_JIRA_POSTMORTEM=True`.

### Connection settings (required with `ENABLE_CONFLUENCE`)

- [`CONFLUENCE_URL`][firefighter.firefighter.settings.components.confluence.CONFLUENCE_URL]
- [`CONFLUENCE_USERNAME`][firefighter.firefighter.settings.components.confluence.CONFLUENCE_USERNAME]
- [`CONFLUENCE_API_KEY`][firefighter.firefighter.settings.components.confluence.CONFLUENCE_API_KEY]
- [`CONFLUENCE_MOCK_CREATE_POSTMORTEM`][firefighter.firefighter.settings.components.confluence.CONFLUENCE_MOCK_CREATE_POSTMORTEM]: default: `False`

### Post-mortem settings (required with `ENABLE_CONFLUENCE_POSTMORTEM`)

- [`CONFLUENCE_POSTMORTEM_TEMPLATE_PAGE_ID`][firefighter.firefighter.settings.components.confluence.CONFLUENCE_POSTMORTEM_TEMPLATE_PAGE_ID]
- [`CONFLUENCE_POSTMORTEM_FOLDER_ID`][firefighter.firefighter.settings.components.confluence.CONFLUENCE_POSTMORTEM_FOLDER_ID]
- [`CONFLUENCE_POSTMORTEM_SPACE`][firefighter.firefighter.settings.components.confluence.CONFLUENCE_POSTMORTEM_SPACE]

### Runbook settings (required with `ENABLE_CONFLUENCE_RUNBOOKS`)

- [`CONFLUENCE_RUNBOOKS_FOLDER_ID`][firefighter.firefighter.settings.components.confluence.CONFLUENCE_RUNBOOKS_FOLDER_ID]


## Pagerduty integration

- [`ENABLE_PAGERDUTY`][firefighter.firefighter.settings.components.pagerduty.ENABLE_PAGERDUTY]: default: `False`
- [`PAGERDUTY_API_KEY`][firefighter.firefighter.settings.components.pagerduty.PAGERDUTY_API_KEY]
- [`PAGERDUTY_ACCOUNT_EMAIL`][firefighter.firefighter.settings.components.pagerduty.PAGERDUTY_ACCOUNT_EMAIL]
- [`PAGERDUTY_URL`][firefighter.firefighter.settings.components.pagerduty.PAGERDUTY_URL]: default: `https://api.pagerduty.com`

## Other settings

### Django

- [`CSRF_TRUSTED_ORIGINS`][CSRF_TRUSTED_ORIGINS]
- [`TIME_ZONE`][TIME_ZONE]
- [`SECRET_KEY`][SECRET_KEY]

## Mapping environment variables

k/v pairs separated by `,` and `:`

`FF_ENV_VAR_MAPPING=FIREFIGHTER_NAME:MY_CUSTOM_ENV_VAR_NAME,FIREFIGHTER_OTHER_NAME:MY_OTHER_CUSTOM_ENV_VAR_NAME`

Useful for mapping environment variables to the ones used by FireFighter.

!!! warning
    Content of the target environment variables will be overwritten.
