"""Deleting an API token, from the back-office or in code.

The back-office works on `APITokenProxy`, whose `pk` is the id of the user so that a token is
addressed by its user. Django deletes by `pk`: without care, deleting a token deletes nothing
and reports no error, and the token stays valid.
"""

from __future__ import annotations

import pytest
from django.test import RequestFactory
from rest_framework.authtoken.models import Token

from firefighter.api.models import APITokenProxy
from firefighter.firefighter.admin import admin_custom
from firefighter.incidents.factories import UserFactory
from firefighter.incidents.models.user import User


@pytest.fixture
def token_owner() -> User:
    return UserFactory.create()


@pytest.fixture
def token(token_owner: User) -> Token:
    return Token.objects.create(user=token_owner)


@pytest.mark.django_db
class TestDeleteAnAPIToken:
    @staticmethod
    @pytest.mark.usefixtures("token")
    def test_from_the_back_office(token_owner: User) -> None:
        """What the delete page of the back-office does, once the deletion is confirmed."""
        token_admin = admin_custom.site._registry[APITokenProxy]
        request = RequestFactory().post("/")
        request.user = UserFactory.create(is_staff=True, is_superuser=True)

        # The back-office addresses a token by the id of its user
        token_in_admin = token_admin.get_object(request, str(token_owner.pk))
        assert token_in_admin is not None
        token_admin.delete_model(request, token_in_admin)

        assert not Token.objects.filter(user=token_owner).exists()

    @staticmethod
    def test_a_new_token_can_be_created_after_the_deletion(
        token: Token, token_owner: User
    ) -> None:
        """A user has one token: rotating it means deleting it, then creating another."""
        old_value = token.key

        APITokenProxy.objects.get(user=token_owner).delete()
        new_token = Token.objects.create(user=token_owner)

        assert new_token.key != old_value
        assert Token.objects.filter(user=token_owner).count() == 1

    @staticmethod
    @pytest.mark.usefixtures("token")
    def test_an_instance(token_owner: User) -> None:
        deleted, _ = APITokenProxy.objects.get(user=token_owner).delete()

        assert deleted == 1
        assert not Token.objects.filter(user=token_owner).exists()

    @staticmethod
    @pytest.mark.usefixtures("token")
    def test_a_queryset_only_deletes_its_own_tokens(token_owner: User) -> None:
        other = Token.objects.create(user=UserFactory.create())

        deleted, _ = APITokenProxy.objects.filter(user=token_owner).delete()

        assert deleted == 1
        assert not Token.objects.filter(user=token_owner).exists()
        assert Token.objects.filter(pk=other.pk).exists()
