from __future__ import annotations

import io
import logging
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast

from django.conf import settings
from httpx import HTTPError
from jira.exceptions import JIRAError

from firefighter.firefighter.http_client import HttpClient
from firefighter.firefighter.utils import get_in
from firefighter.jira_app.client import JiraClient
from firefighter.jira_app.models import JiraUser
from firefighter.raid.models import FeatureTeam

if TYPE_CHECKING:
    from collections.abc import Callable

    from jira import Issue, Project

    from firefighter.raid.types import (
        JiraObject,
    )

logger = logging.getLogger(__name__)

RAID_JIRA_PROJECT_KEY: Final[str] = settings.RAID_JIRA_PROJECT_KEY
RAID_DEFAULT_JIRA_QRAFT_USER_ID: Final[str] = settings.RAID_DEFAULT_JIRA_QRAFT_USER_ID
TOOLBOX_URL: Final[str] = settings.RAID_TOOLBOX_URL
# XXX Do not hardcode this, it should be a setting or fetched from Jira
RAID_JIRA_WORKFLOW_NAME: Final[str] = "Incident workflow - v2023.03.13"


class JiraAttachmentError(Exception):
    pass


def _is_invalid_reporter_error(err: JIRAError) -> bool:
    """Tell whether Jira refused an issue because of its reporter account."""
    if err.status_code != HTTPStatus.BAD_REQUEST or err.response is None:
        return False
    try:
        body = err.response.json()
    except ValueError:
        return False
    errors = body.get("errors") if isinstance(body, dict) else None
    return isinstance(errors, dict) and "reporter" in errors


class RaidJiraClient(JiraClient):
    def create_issue(  # noqa: PLR0912, PLR0913, C901
        self,
        *,
        issuetype: str | None,
        summary: str,
        description: str,
        assignee: str | None,
        reporter: str,
        priority: int | None,
        labels: list[str] | None = None,
        zoho_desk_ticket_id: str | int | None = None,
        zendesk_ticket_id: str | int | None = None,
        is_seller_in_golden_list: bool | None = None,
        is_key_account: bool | None = None,
        seller_contract_id: int | str | None = None,
        suggested_team_routing: str | None = None,
        business_impact: str | None = None,
        platform: str | None = None,
        environments: list[str] | None = None,
        incident_category: str | None = None,
        project: str | None = None,
        on_created: Callable[[str], None] | None = None,
    ) -> JiraObject:
        """Create an issue, and return it as Jira stores it.

        `on_created`, when given, is called with the key of the issue as soon as Jira has
        created it, before the issue is read back: a failure after this call leaves an issue
        in Jira, that the caller can find by its key.
        """
        description_addendum: list[str] = []
        extra_args: dict[str, Any] = {}
        if assignee:
            extra_args["assignee"] = {"id": assignee}
        if labels is None:
            labels = [""]
        if priority is None:
            priority_value = "-"
        else:
            if not 1 <= priority <= 5:
                raise ValueError("Priority must be between 1 and 5")
            priority_value = str(priority)
        if zoho_desk_ticket_id:
            extra_args["customfield_10896"] = str(zoho_desk_ticket_id)
        if zendesk_ticket_id:
            extra_args["customfield_10895"] = str(zendesk_ticket_id)

        if seller_contract_id:
            description_addendum.append(
                f"Seller link to TOOLBOX: {TOOLBOX_URL}?seller_id={seller_contract_id}"
            )
            extra_args["customfield_10908"] = str(seller_contract_id)
        if is_seller_in_golden_list is True:
            labels = [*labels, "goldenList"]
        if is_key_account is True:
            labels = [*labels, "keyAccount"]
        if suggested_team_routing and suggested_team_routing != "SBI":
            description_addendum.append(
                f"Suggested team to be routed: *{suggested_team_routing}*"
            )
        if business_impact and business_impact != "N/A":
            if business_impact not in {"Lowest", "Low", "Medium", "High", "Highest"}:
                raise ValueError("Business impact must be Lowest, Low, Medium, High or Highest")
            extra_args["customfield_10936"] = {"value": business_impact}
        if platform:
            platform = platform.replace("platform-", "")
            extra_args["customfield_10201"] = {"value": platform}
        if environments:
            extra_args["customfield_11049"] = [{"value": e} for e in environments]
        if incident_category and settings.RAID_JIRA_INCIDENT_CATEGORY_FIELD:
            extra_args[settings.RAID_JIRA_INCIDENT_CATEGORY_FIELD] = {"value": incident_category}
        if len(description_addendum) > 0:
            description_addendum_str = "\n *Additional Information* \n" + "\n".join(
                description_addendum
            )
            description += description_addendum_str
        if project is None:
            try:
                feature_team = FeatureTeam.objects.get(name=suggested_team_routing)
            except FeatureTeam.DoesNotExist:
                feature_team = None
            project = (
                feature_team.jira_project_key if feature_team else RAID_JIRA_PROJECT_KEY
            )

        issue_fields: dict[str, Any] = {
            "summary": summary,
            "issuetype": {"name": issuetype},
            "reporter": {"id": reporter},
            "customfield_11064": {"value": priority_value},
            "labels": labels,
            **extra_args,
        }
        issue = self._create_issue_with_reporter_fallback(
            project, description, suggested_team_routing, issue_fields, on_created
        )
        return self._jira_object(issue.raw)

    def _create_issue_with_reporter_fallback(
        self,
        project: str,
        description: str,
        suggested_team_routing: str | None,
        issue_fields: dict[str, Any],
        on_created: Callable[[str], None] | None = None,
    ) -> Issue:
        """Create the issue, retrying once with another reporter if Jira refuses it.

        A cached Jira account id is refused when the person's Atlassian account was
        recreated or migrated: the ticket must not be lost for that.
        """
        try:
            return self._create_issue_with_fallback(
                project, description, suggested_team_routing, issue_fields, on_created
            )
        except JIRAError as err:
            reporter: str = issue_fields["reporter"]["id"]
            if (
                not _is_invalid_reporter_error(err)
                or reporter == RAID_DEFAULT_JIRA_QRAFT_USER_ID
            ):
                raise
            new_reporter, description = self._replace_invalid_reporter(
                reporter, description
            )
        return self._create_issue_with_fallback(
            project,
            description,
            suggested_team_routing,
            {**issue_fields, "reporter": {"id": new_reporter}},
            on_created,
        )

    def _replace_invalid_reporter(
        self, reporter: str, description: str
    ) -> tuple[str, str]:
        """Find a reporter Jira accepts, in place of a refused account id.

        The person's Jira account is refreshed when Jira knows them under a new account
        id. Otherwise the issue is reported by the default account and names the person
        in its description, rather than being lost.

        Returns:
            tuple[str, str]: the account id to report with, and the description to use.
        """
        refreshed = self.refresh_jira_user(reporter)
        if refreshed is not None:
            logger.warning(
                f"Jira refused reporter account {reporter}: refreshed to {refreshed.id} "
                f"for user {refreshed.user_id}"
            )
            return refreshed.id, description
        jira_user = (
            JiraUser.objects.select_related("user").filter(id=reporter).first()
        )
        reported_by = jira_user.user.email if jira_user else reporter
        logger.error(
            f"Jira refused reporter account {reporter} ({reported_by}) and no other "
            "account was found: issue created with the default account. Fix this "
            "user's Jira account mapping."
        )
        description += (
            f"\n\n_Reported by {reported_by}: their Jira account was refused by Jira, "
            "the ticket was created with the default account instead._"
        )
        return RAID_DEFAULT_JIRA_QRAFT_USER_ID, description

    def _create_issue_with_fallback(
        self,
        project: str,
        description: str,
        suggested_team_routing: str | None,
        issue_fields: dict[str, Any],
        on_created: Callable[[str], None] | None = None,
    ) -> Issue:
        """Create the issue in `project`, falling back to the default project on a 403.

        A feature team project may be archived, or not grant "Create Issues" to our
        Jira account: the ticket is then created in the default project rather than lost.
        """
        try:
            return self._post_issue(project, description, issue_fields, on_created)
        except JIRAError as err:
            if err.status_code != 403 or project == RAID_JIRA_PROJECT_KEY:
                raise
            logger.exception(
                f"Jira refused to create an issue in project {project} "
                f"(feature team: {suggested_team_routing}), falling back to "
                f"{RAID_JIRA_PROJECT_KEY}: {err.text}"
            )
        description += (
            f"\n\n_Automatic creation in the {project} project was refused by Jira "
            f"(archived project or missing permission): created in {RAID_JIRA_PROJECT_KEY} instead._"
        )
        return self._post_issue(
            RAID_JIRA_PROJECT_KEY, description, issue_fields, on_created
        )

    def _post_issue(
        self,
        project: str,
        description: str,
        issue_fields: dict[str, Any],
        on_created: Callable[[str], None] | None,
    ) -> Issue:
        """Create the issue and return it as Jira stores it.

        With `on_created`, the two requests `JIRA.create_issue` makes by default (create, then
        read back) are made one after the other here, to call it in between.
        """
        if on_created is None:
            return self.jira.create_issue(
                project=project, description=description, **issue_fields
            )
        created = self.jira.create_issue(
            project=project, description=description, prefetch=False, **issue_fields
        )
        on_created(created.key)
        return self.jira.issue(created.key)

    def get_issue(self, issue_key: str) -> JiraObject:
        """The issue with this key, as `create_issue` returns it."""
        return self._jira_object(self.jira.issue(issue_key).raw)

    def find_issues_with_label(self, label: str) -> list[tuple[datetime, JiraObject]]:
        """The issues that carry this label, oldest first, with the time Jira created them.

        Jira's search may not show an issue created a few seconds ago.
        """
        issues = self.jira.search_issues(
            f'labels = "{label}" ORDER BY created ASC', maxResults=20
        )
        return [
            (
                # Such as `2026-12-17T10:00:00.000+0100`
                datetime.fromisoformat(issue.raw["fields"]["created"]),
                self._jira_object(issue.raw),
            )
            for issue in issues
        ]

    def get_project_creation_problem(self, project_key: str) -> str | None:
        """Tell why issues cannot be created in a Jira project, or None if they can.

        Catches projects archived or deleted in Jira, and projects our Jira account
        cannot see or create issues in.
        """
        try:
            project = self.jira.project(project_key)
        except JIRAError as err:
            if err.status_code == 404:
                return "not found (deleted, or not visible to our Jira account)"
            raise
        if project.raw.get("archived"):
            return "archived"
        permissions = self.jira.my_permissions(
            projectKey=project_key, permissions="CREATE_ISSUES"
        )["permissions"]
        if not permissions["CREATE_ISSUES"]["havePermission"]:
            return "not open to issue creation for our Jira account"
        return None

    def get_projects(self) -> list[Project]:
        return self.jira.projects()

    def get_issue_labels(self, issue_id: str | int) -> list[str]:
        """Return the labels of a Jira issue."""
        return list(self.jira.issue(str(issue_id), fields="labels").fields.labels)

    def update_issue_fields(self, issue_id: str | int, **fields: Any) -> None:
        """Update Jira issue fields (supports custom fields like customfield_11064)."""
        issue = self.jira.issue(str(issue_id))
        issue.update(fields=fields)

    @staticmethod
    def add_attachments_to_issue(issue_id: str | int, urls: list[str]) -> None:
        """Add attachments to a Jira issue.

        Args:
            issue_id (str | int): the Jira issue id
            urls (list[str]): list of urls to the attachments

        Raises:
            JiraAttachmentError: if there is an error while adding any attachment
        """
        http_client = HttpClient()
        for i, url in enumerate(urls):
            index = url.rfind(".")
            extension = url[index:]
            try:
                response = http_client.get(url)
                response.raise_for_status()  # Raises an exception if status code is not 2XX

                in_memory_file = io.BytesIO(response.content)

                client.jira.add_attachment(
                    issue=issue_id,
                    attachment=in_memory_file,
                    filename=f"image{i}{extension}",
                )

            except (HTTPError, JIRAError) as err:
                msg = f"Error while adding attachment to issue: {err}"
                raise JiraAttachmentError(msg) from err

    @staticmethod
    def _jira_object(issue: dict[str, Any]) -> JiraObject:
        if issue_id := issue.get("id"):
            jira_id = int(cast("str", issue_id))
        else:
            raise TypeError("Jira ID not found")

        jira_key = issue.get("key")
        jira_assignee_id = get_in(issue, ["fields", "assignee", "accountId"])
        jira_reporter_id = get_in(issue, ["fields", "reporter", "accountId"])
        jira_description = get_in(issue, ["fields", "description"])
        jira_summary = get_in(issue, ["fields", "summary"])
        jira_issue_type = get_in(issue, ["fields", "issuetype", "name"])
        # If any field is not string
        if None in {
            jira_reporter_id,
            jira_description,
            jira_summary,
            jira_issue_type,
        }:
            raise TypeError("Jira object has wrong type")

        if jira_key is None:
            raise TypeError("Jira key is None")

        return {
            "id": jira_id,
            "key": jira_key,
            "project_key": str(jira_key.split("-")[0]),
            "assignee_id": jira_assignee_id,
            "reporter_id": jira_reporter_id,
            "description": jira_description,
            "summary": jira_summary,
            "issue_type": jira_issue_type,
            "business_impact": get_in(
                issue, ["fields", "customfield_10936", "value"], default=""
            ),
        }


client = RaidJiraClient()
