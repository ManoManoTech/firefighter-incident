from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

from django.conf import settings
from django.db import router
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from rest_framework.authtoken.models import Token

if TYPE_CHECKING:
    import uuid
    from collections.abc import Sequence


class APIToken(Token):
    class Meta(TypedModelMeta):
        default_permissions: ClassVar[Sequence[str]] = []
        proxy = True


class APITokenProxy(APIToken):
    """Proxy mapping pk to user pk for use in admin.

    Overrides default permissions.
    """

    @property
    def pk(self: Self) -> uuid.UUID:
        return cast("uuid.UUID", self.user_id)  # pyright: ignore[reportGeneralTypeIssues]

    def delete(
        self,
        using: Any = None,
        keep_parents: bool = False,  # noqa: ARG002, FBT002
    ) -> tuple[int, dict[str, int]]:
        """Delete through the concrete `Token`.

        The inherited delete matches the `key` column against `pk`, the id of the user here:
        it deletes nothing and reports no error, so that a token deleted in the back-office
        stayed valid.
        """
        using = using or router.db_for_write(self.__class__, instance=self)
        return Token.objects.using(using).filter(key=self.key).delete()

    class Meta(TypedModelMeta):
        permissions = [
            ("can_edit_any", "Can reassign token to any user"),
            ("can_add_any", "Can add token to any user"),
            ("can_view_any", "Can view token of all users"),
            ("can_delete_any", "Can delete token of any user"),
            ("can_add_own", "Can add own tokens"),
            ("can_view_own", "Can view own tokens"),
            ("can_delete_own", "Can delete own tokens"),
        ]
        default_permissions: ClassVar[Sequence[str]] = []
        proxy = "rest_framework.authtoken" in settings.INSTALLED_APPS
        abstract = "rest_framework.authtoken" not in settings.INSTALLED_APPS
        verbose_name = _("API Token")
        verbose_name_plural = _("API Tokens")
