from __future__ import annotations

import json
import logging
import time
import urllib.parse
from functools import cached_property
from typing import TYPE_CHECKING, Any, cast

from django import db
from django.conf import settings
from jira import JIRA, exceptions
from jira import User as JiraAPIUser

from firefighter.incidents.models.user import User
from firefighter.jira_app.models import JiraIssue, JiraUser
from firefighter.jira_app.types import (
    Status,
    StatusTransitionInfo,
    Transition,
    WorkflowBuilderResponse,
)
from firefighter.jira_app.utils import (
    EXCLUDED_TRANSITION_NAMES,
    get_status_id_from_name,
    get_transitions_to_apply,
    pythonic_keys,
)

if TYPE_CHECKING:
    from requests import Response

logger = logging.getLogger(__name__)


RAID_JIRA_API_URL: str = settings.RAID_JIRA_API_URL


class JiraUserNotFoundError(Exception):
    pass


class JiraUserDatabaseError(Exception):
    pass


class JiraAPIError(Exception):
    pass


class SlackNotificationError(Exception):
    pass


class AccountIdJIRA(JIRA):
    """JIRA client whose `add_watcher` takes a Jira Cloud account id as-is.

    Since jira 3.6, `JIRA.add_watcher` resolves its argument through a user
    search (`search_users(query=...)`) before posting it, so passing an
    account id depends on the search matching it
    (https://github.com/pycontribs/jira/issues/1855). FireFighter always
    knows the account id, so it posts it directly, as jira < 3.6 did.
    """

    def add_watcher(self, issue: str | int, watcher: str) -> Response:
        url = self._get_url(f"issue/{issue}/watchers")
        return self._session.post(url, data=json.dumps(watcher))


class JiraClient:
    def __init__(self) -> None:
        self.url = RAID_JIRA_API_URL

    @cached_property
    def jira(self) -> JIRA:
        return AccountIdJIRA(
            server=self.url,
            basic_auth=(
                settings.RAID_JIRA_API_USER,
                settings.RAID_JIRA_API_PASSWORD,
            ),
            options={"headers": settings.FF_HTTP_CLIENT_ADDITIONAL_HEADERS or {}},
        )

    def add_comment(self, issue_id: str | int, body: str) -> None:
        """Add a comment to a Jira issue, as the FireFighter service account.

        Args:
            issue_id (str | int): Jira issue id
            body (str): comment text, in Jira wiki markup
        """
        self.jira.add_comment(str(issue_id), body)

    def get_issue_status_name(self, issue_id: str | int) -> str:
        """Return the name of the current status of a Jira issue.

        Args:
            issue_id (str | int): Jira issue id
        """
        return str(self.jira.issue(str(issue_id), fields="status").fields.status.name)

    def transition_issue_by_name(
        self,
        issue_id: str | int,
        transition_name: str,
        *,
        fields: dict[str, Any] | None = None,
        comment: str | None = None,
    ) -> None:
        """Apply one transition, by name, with the fields and comment its screen requires.

        Unlike `transition_issue_auto`, which walks a path of screen-free transitions,
        this applies a transition chosen on purpose (e.g. "Reject" with its reason).

        Raises:
            ValueError: the transition is not available from the issue's current status
        """
        issue_id = str(issue_id)
        available = {t["name"]: t["id"] for t in self.jira.transitions(issue_id)}
        transition_id = available.get(transition_name)
        if transition_id is None:
            err_msg = f"Transition '{transition_name}' is not available on issue {issue_id} (available: {sorted(available)})"
            raise ValueError(err_msg)
        self.jira.transition_issue(
            issue=issue_id, transition=transition_id, fields=fields or {}, comment=comment
        )

    def transition_issue_auto(
        self, issue_id: str | int, target_status_name: str, workflow_name: str
    ) -> None:
        """Attempts to close an issue by applying transitions to it.

        Args:
            issue_id (str | int): Jira issue id
            target_status_name (str): target status name
            workflow_name (str): workflow name
        """
        issue_id = str(issue_id)
        transitions_info = self._get_transitions(
            self._get_project_config_workflow_from_builder_base(workflow_name)
        )
        if len(transitions_info) == 0:
            logger.error(
                f"Could not find transitions for issue id={issue_id}! Not closing issue."
            )

        # Get closed state id
        # XXX Use a list of closed states to support multiple workflows, or better
        closed_state_id = get_status_id_from_name(transitions_info, target_status_name)
        if closed_state_id is None:
            logger.warning(
                f"Could not find target status '{target_status_name}' id for issue {issue_id}! Not closing issue."
            )
            return

        # Get current issue status
        issue = self.jira.issue(issue_id)
        current_status_id = int(issue.fields.status.id)

        # Only start with a transition Jira offers on this issue: the workflow
        # graph also holds transitions whose condition fails here (e.g. "Go back
        # to incoming" from "Reporter validation").
        available_transitions = {
            int(t["to"]["id"]): t["name"]
            for t in self.jira.transitions(issue_id)
            if t["name"] not in EXCLUDED_TRANSITION_NAMES
        }

        # Get transitions to apply
        transitions_to_apply = get_transitions_to_apply(
            current_status_id,
            transitions_info,
            closed_state_id,
            available_transitions=available_transitions,
        )

        if len(transitions_to_apply) == 0:
            if current_status_id == closed_state_id:
                logger.info(
                    f"Issue {issue_id} is already at target status "
                    f"'{target_status_name}'. Nothing to do."
                )
            else:
                logger.warning(
                    f"No transition path found for issue {issue_id} from status "
                    f"id={current_status_id} to target '{target_status_name}'. "
                    f"Leaving issue unchanged."
                )
            return

        # Apply transitions sequentially. A screen on a transition is fine as long
        # as it has no required field (we submit an empty field set). If a transition
        # ever fails (e.g. a field was later made required), stop and surface the
        # error rather than leaving the issue half-transitioned.
        for transition in transitions_to_apply:
            logger.debug(f"Running transition: {transition}")
            try:
                self.jira.transition_issue(
                    issue=issue_id,
                    transition=transition,
                    fields={},
                )
            except Exception:
                logger.exception(
                    "Failed to apply transition '%s' on issue %s while moving to "
                    "'%s'. Aborting remaining transitions; issue may be partially "
                    "transitioned.",
                    transition,
                    issue_id,
                    target_status_name,
                )
                raise

    def _fetch_jira_user(self, username: str) -> JiraAPIUser:
        """Fetches a Jira user from the Jira API.

        Args:
            username (str): username of the Jira user (e.g. john.doe)

        Raises:
            ValueError: Empty username
            JiraUserNotFoundError: User not found in Jira

        Returns:
            JiraAPIUser: Jira API user object
        """
        if username is None or username == "":
            invalid_username_log = f"Invalid username '{username}'"
            raise ValueError(invalid_username_log)
        response = self.jira.search_users(query=username)
        if len(response) == 0:
            raise JiraUserNotFoundError("User not found in Jira.")
        if len(response) > 1:
            # Get the first user that matches the email address
            jira_user = next(
                (
                    user
                    for user in response
                    if user.raw.get("emailAddress", "a@b").split("@")[0] == username
                ),
                None,
            )
            if jira_user is None:
                err_msg = f"More than one JIRA user found for username '{username}'."
                raise JiraUserNotFoundError(err_msg)
            return jira_user
        return response[0]

    def get_jira_user_from_user(self, user: User) -> JiraUser:
        """Fetches a Jira user from the Jira API.

        Args:
            user (User): User object

        Raises:
            JiraUserNotFoundError: User not found in Jira

        Returns:
            JiraAPIUser: Jira API user object
        """
        # Check if user has a Jira user
        if hasattr(user, "jira_user") and user.jira_user:
            return user.jira_user

        username = user.email.split("@")[0]
        jira_user = self._fetch_jira_user(username)

        return JiraUser.objects.update_or_create(
            id=jira_user.raw.get("accountId"), defaults={"user": user}
        )[0]

    def refresh_jira_user(self, jira_account_id: str) -> JiraUser | None:
        """Re-resolve a cached Jira account id that Jira no longer accepts.

        A cached `JiraUser` is never revalidated, so when a person's Atlassian account
        is recreated or migrated, Jira refuses the old account id. Look the person up
        again by email: if Jira knows them under a new account id, move the cached
        `JiraUser`, and the issues pointing at it, to that id.

        Args:
            jira_account_id (str): the account id Jira refused

        Returns:
            JiraUser | None: the refreshed Jira user, or None when the account id is not
                cached, the user search fails, or Jira does not give exactly one other
                active Atlassian account with the person's email.
        """
        jira_user = (
            JiraUser.objects.select_related("user").filter(id=jira_account_id).first()
        )
        if jira_user is None:
            return None
        email = jira_user.user.email
        if not email:
            return None
        # The old account usually still exists, deactivated, with the same email:
        # keep only the other active Atlassian account of this exact email.
        try:
            hits = self.jira.search_users(query=email)
        except exceptions.JIRAError:
            logger.exception("Jira user search failed for %s", jira_account_id)
            return None
        candidates = {
            hit.raw.get("accountId")
            for hit in hits
            if self._is_same_active_person(hit.raw, email)
        } - {None, "", jira_account_id}
        if len(candidates) != 1:
            return None
        new_account_id = candidates.pop()
        if JiraUser.objects.filter(id=new_account_id).exists():
            # Already mapped to another user: not ours to reassign.
            return None
        # The foreign keys to JiraUser are deferred: the primary key and its
        # references can change in the same transaction.
        with db.transaction.atomic():
            JiraUser.objects.filter(id=jira_account_id).update(id=new_account_id)
            JiraIssue.objects.filter(reporter_id=jira_account_id).update(
                reporter_id=new_account_id
            )
            JiraIssue.objects.filter(assignee_id=jira_account_id).update(
                assignee_id=new_account_id
            )
        return JiraUser.objects.get(id=new_account_id)

    @staticmethod
    def _is_same_active_person(raw: dict[str, Any], email: str) -> bool:
        """Whether a Jira user search hit is the active Atlassian account of `email`.

        The user search is fuzzy, and a service desk customer account can share the
        email: only an exact email match on an active Atlassian account is trusted.
        """
        found_email = (raw.get("emailAddress") or "").lower()
        return (
            found_email == email.lower()
            and raw.get("active", True) is not False
            and raw.get("accountType", "atlassian") == "atlassian"
        )

    def get_jira_user_from_jira_id(self, jira_account_id: str) -> JiraUser:
        """Look for a Jira User in DB, if not found, fetch it from Jira API.

        Args:
            jira_account_id (str): Jira account id

        Raises:
            JiraUserNotFoundError: User not found in Jira nor in DB
            JiraUserDatabaseError: Unable to create user in DB
            ValueError: Empty jira_account_id

        Returns:
            JiraUser: Jira user object
        """
        if jira_account_id is None or jira_account_id == "":
            err_msg = f"Jira account id is empty ('{jira_account_id}')"
            raise ValueError(err_msg)

        # Look in the DB
        try:
            return JiraUser.objects.get(id=jira_account_id)
        except JiraUser.DoesNotExist:
            logger.debug(
                f"Jira user {jira_account_id} not found in DB, fetching from Jira API"
            )
        logger.info("User %s not found in DB. Check sync user task.", jira_account_id)

        # Look on JIRA API
        jira_api_user, email = self._get_user_from_api(jira_account_id)

        username: str = email.split("@")[0]
        # Check if we have user with same email
        try:
            user: User = User.objects.select_related("jira_user").get(email=email)
            if (
                hasattr(user, "jira_user")
                and user.jira_user
                and isinstance(user.jira_user, JiraUser)
            ):
                return user.jira_user
            try:
                return JiraUser.objects.create(
                    id=jira_account_id,
                    user=user,
                )
            except db.IntegrityError as e:
                logger.exception("Error creating user %s", jira_account_id)
                raise JiraUserDatabaseError("Unable to create user") from e

        except User.DoesNotExist:
            logger.warning("User %s not found in DB. Creating it...", jira_account_id)
            user = self._create_user_from_jira_info(
                jira_account_id, jira_api_user, email, username
            )

        try:
            return JiraUser.objects.create(
                id=jira_account_id,
                user=user,
            )
        except db.IntegrityError as e:
            logger.exception("Error creating user %s", jira_account_id)
            raise JiraUserDatabaseError("Unable to create user") from e

    def get_watchers_from_jira_ticket(
        self, jira_issue_id: int | str
    ) -> list[JiraAPIUser]:
        """Fetch watchers for a specific Jira ticket from Jira API.

        Args:
            jira_issue_id (str | int): Jira issue id

        Raises:
            ValueError: Empty issue id

        Returns:
            list(JiraAPIUser): List of Jira users object, or empty list if ticket doesn't exist
        """
        try:
            watchers = self.jira.watchers(jira_issue_id).raw.get("watchers")
        except exceptions.JIRAError as e:
            if e.status_code == 404:
                logger.warning(
                    "Jira ticket %s not found or no permission to access it. Cannot fetch watchers.",
                    jira_issue_id,
                )
                return []
            raise
        else:
            if len(watchers) == 0:
                logger.debug("No watchers found for jira_issue_id '%s'.", jira_issue_id)
            return watchers

    @staticmethod
    def _create_user_from_jira_info(
        jira_account_id: str,
        jira_api_user: JiraAPIUser,
        email: str,
        username: str,
    ) -> User:
        name = jira_api_user.raw.get("displayName")
        if not name or not isinstance(name, str):
            logger.warning("User %s has no display name, using email as name", email)
            name = email.split("@", maxsplit=1)[0]
        try:
            user: User = User.objects.create(
                name=name,
                email=email,
                username=username,
            )

        except db.IntegrityError as e:
            logger.exception("Error creating user %s", jira_account_id)
            raise JiraUserDatabaseError("Unable to create user") from e
        return user

    def _get_user_from_api(self, jira_account_id: str) -> tuple[JiraAPIUser, str]:
        try:
            jira_api_user = self.jira.user(jira_account_id)
            email: str | None = jira_api_user.raw.get("emailAddress")

        except exceptions.JIRAError as e:
            logger.exception("Error getting user %s", jira_account_id)
            raise JiraUserNotFoundError("User not Found") from e

        if email is None:
            logger.warning("User %s has no email address", jira_account_id)
            raise JiraUserNotFoundError("User not Found: no email address for user")
        return jira_api_user, email

    def _get_project_config_workflow_from_builder_base(
        self, workflow_name: str
    ) -> WorkflowBuilderResponse:
        ts_ms = int(time.time() * 1000)
        # XXX Incident workflow name resolution
        # XXX Check if INCIDENT is configured the same way, try to get it dynamically
        workflow_name_url_encoded = urllib.parse.quote_plus(workflow_name)

        get_workflow = f"/rest/workflowDesigner/latest/workflows?name={workflow_name_url_encoded}&_={ts_ms}&draft=false"
        url = f"{self.jira.server_url}{get_workflow}"

        # XXX Try catch
        # XXX Override Jira Class / split client and service
        res = self.jira._session.get(  # noqa: SLF001
            url,
            headers=self.jira._options["headers"],  # noqa: SLF001
        ).json()
        statuses: list[dict[str, Any]] = res["layout"]["statuses"]
        transitions: list[dict[str, Any]] = res["layout"]["transitions"]
        statuses = pythonic_keys(statuses)
        transitions = pythonic_keys(transitions)
        for transition in transitions:
            # XXX: Ugly, make a helper and make sure it's safe
            transition["source_id"] = int(
                transition["source_id"]
                .replace("S<", "")
                .replace(">", "")
                .replace("I<", "")
            )
            transition["target_id"] = int(
                transition["target_id"]
                .replace("S<", "")
                .replace(">", "")
                .replace("I<", "")
            )
            if "source_angle" in transition:
                del transition["source_angle"]
            if "target_angle" in transition:
                del transition["target_angle"]

        for status in statuses:
            status["id"] = int(
                status["id"].replace("S<", "").replace(">", "").replace("I<", "")
            )
            if "x" in status:
                del status["x"]
            if "y" in status:
                del status["y"]

        return WorkflowBuilderResponse(
            statuses=cast("list[Status]", statuses),
            transitions=cast("list[Transition]", transitions),
        )

    @staticmethod
    def _get_transitions(
        workflow_builder_response: WorkflowBuilderResponse,
    ) -> list[StatusTransitionInfo]:
        statuses_info_list: list[StatusTransitionInfo] = []

        statuses: list[Status] = workflow_builder_response["statuses"]
        transitions: list[Transition] = workflow_builder_response["transitions"]

        step_id_to_status_id: dict[int, int] = {
            status["step_id"]: int(status.get("status_id", status["step_id"]))
            for status in statuses
        }
        status_id_to_name: dict[int, str] = {
            step_id_to_status_id[status["step_id"]]: status["name"]
            for status in statuses
        }

        for transition in transitions:
            if transition["name"] in EXCLUDED_TRANSITION_NAMES:
                logger.debug(f"Ignoring Transition {transition['name']}: excluded")
                continue
            if "screen_name" in transition:
                # A screen does NOT make a transition unusable over the API: it
                # only fails if the screen has a *required* field (we submit an
                # empty field set). Keeping screened transitions in the graph
                # avoids the path-finder being forced onto undesirable detours
                # to reach statuses whose only direct transitions are screened
                # (e.g. "Reporter validation" -> see GT-2184).
                logger.debug(
                    "Including Transition %s despite screen_name: %s",
                    transition["name"],
                    transition["screen_name"],
                )
            if transition["initial"]:
                logger.debug(f"Ignoring Transition {transition['name']} is initial")
                continue

            source_id = step_id_to_status_id.get(transition["source_id"])
            target_id = step_id_to_status_id.get(transition["target_id"])

            if source_id is None or target_id is None:
                logger.info(
                    f"Ignoring Transition {transition['name']}: unknown step {transition['source_id']} or {transition['target_id']} not in {step_id_to_status_id}"
                )
                continue  # Ignore transitions that refer to non-existent statuses

            # Prepare _StatusTransitionInfo
            status_transition_info: StatusTransitionInfo = {
                "status_id": source_id,
                "status_name": status_id_to_name[source_id],
                "target_statuses": {target_id},
                "transition_to_status": {target_id: transition["name"]},
            }

            # Check if the status already exists in the list
            for existing_info in statuses_info_list:
                if existing_info["status_id"] == source_id:
                    existing_info["target_statuses"].add(target_id)
                    existing_info["transition_to_status"][target_id] = transition[
                        "name"
                    ]
                    break
            else:
                # If the status doesn't exist in the list, add the new info
                statuses_info_list.append(status_transition_info)

        # For global transitions, add the transition to all statuses
        for transition in transitions:
            if (
                transition["global_transition"]
                and transition["name"] not in EXCLUDED_TRANSITION_NAMES
            ):
                for status_info in statuses_info_list:
                    status_info["target_statuses"].add(
                        step_id_to_status_id[int(transition["target_id"])]
                    )
                    status_info["transition_to_status"][
                        step_id_to_status_id[int(transition["target_id"])]
                    ] = transition["name"]

        return statuses_info_list

    def create_postmortem_issue(
        self,
        project_key: str,
        issue_type: str,
        fields: dict[str, Any],
        parent_issue_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a Jira post-mortem issue with custom fields.

        Args:
            project_key: Jira project key (e.g., "INCIDENT")
            issue_type: Issue type name (e.g., "Post-mortem")
            fields: Dictionary of field IDs to values
            parent_issue_key: Optional parent issue key to link this post-mortem to

        Returns:
            Dictionary with 'key' and 'id' of created issue

        Raises:
            JiraAPIError: If issue creation fails
        """
        try:
            issue_dict: dict[str, Any] = {
                "project": {"key": project_key},
                "issuetype": {"name": issue_type},
                **fields,
            }

            # Create the issue first without parent link
            issue = self.jira.create_issue(fields=issue_dict)
            logger.info(
                "Created post-mortem issue %s in project %s", issue.key, project_key
            )

            # Create issue link to parent if provided
            # Using link instead of parent to avoid hierarchy restrictions
            if parent_issue_key:
                self._create_issue_link_safe(
                    parent_issue_key=parent_issue_key,
                    postmortem_issue_key=issue.key,
                )

        except exceptions.JIRAError as e:
            logger.exception(
                "Failed to create Jira issue in project %s",
                project_key,
                extra={
                    "ff.metric": "integration.error",
                    "ff.integration": "jira",
                    "ff.operation": "create_issue",
                    "ff.jira_status_code": e.status_code,
                },
            )
            error_msg = f"Failed to create Jira issue: {e.status_code} {e.text}"
            raise JiraAPIError(error_msg) from e
        else:
            return {
                "key": issue.key,
                "id": issue.id,
            }

    def _create_issue_link_safe(
        self, parent_issue_key: str, postmortem_issue_key: str
    ) -> None:
        """Create an issue link between parent and post-mortem, with robust error handling.

        This method tries multiple link types in order of preference:
        1. "Relates" - Standard link type
        2. "Blocks" - Alternative link type
        3. "Relates to" - Another common variant

        Args:
            parent_issue_key: Parent incident issue key
            postmortem_issue_key: Post-mortem issue key

        Note:
            This method will not raise exceptions - it logs warnings instead.
            The post-mortem creation should succeed even if linking fails.
        """
        # List of link types to try, in order of preference
        link_types = ["Relates", "Blocks", "Relates to"]

        for link_type in link_types:
            try:
                # Validate that both issues exist before attempting link
                try:
                    self.jira.issue(parent_issue_key)
                    self.jira.issue(postmortem_issue_key)
                except exceptions.JIRAError as validation_error:
                    logger.warning(
                        "Issue validation failed before creating link: %s",
                        validation_error,
                    )
                    return

                # Create the link
                self.jira.create_issue_link(
                    type=link_type,
                    inwardIssue=parent_issue_key,
                    outwardIssue=postmortem_issue_key,
                    comment={
                        "body": f"Post-mortem {postmortem_issue_key} created for incident {parent_issue_key}"
                    },
                )

            except exceptions.JIRAError as link_error:
                logger.warning(
                    "Failed to create issue link (%s) from %s to %s: %s",
                    link_type,
                    parent_issue_key,
                    postmortem_issue_key,
                    link_error,
                )
                # Continue to try next link type
            else:
                logger.info(
                    "Created issue link (%s) from %s to %s",
                    link_type,
                    parent_issue_key,
                    postmortem_issue_key,
                )
                return  # Success - exit early

        # All link types failed
        logger.error(
            "Failed to create any issue link from %s to %s after trying all link types: %s",
            parent_issue_key,
            postmortem_issue_key,
            link_types,
        )

    def assign_issue(self, issue_key: str, account_id: str) -> bool:
        """Assign a Jira issue to a user.

        Args:
            issue_key: Jira issue key (e.g., "INCIDENT-123")
            account_id: Jira account ID of the user

        Returns:
            True if assignment succeeded, False otherwise

        Note:
            This method does not raise exceptions. Assignment failures are logged
            as warnings since assignment is typically an optional operation.
        """
        try:
            self.jira.assign_issue(issue_key, account_id)
        except exceptions.JIRAError as e:
            logger.warning(
                "Failed to assign issue %s to user %s: %s",
                issue_key,
                account_id,
                e.text if hasattr(e, "text") else str(e),
            )
            return False
        else:
            logger.info("Assigned issue %s to user %s", issue_key, account_id)
            return True


client = JiraClient()
