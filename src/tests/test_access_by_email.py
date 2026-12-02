"""Who sees a restricted dataset: the people listed by e-mail, even if they never signed in before.

There is no user table behind the list: access is decided by comparing the e-mail of whoever is
signed in (lower case) with the dataset's ``authorized_users``. So adding an e-mail before the
person has ever opened the platform works, and takes effect the first time they sign in with it.
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dependencies.access import accessible_project_ids
from mflsoildata_orm.models import Project, ProjectMetadata


class _Query:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Db:
    """Just enough of a session for ``accessible_project_ids``."""

    def __init__(self, metas):
        self._metas = metas

    def query(self, entity):
        if entity is ProjectMetadata:
            return _Query(self._metas)
        return _Query([(m.project_id,) for m in self._metas])  # Project.id


def _meta(project_id, level, authorized=None, embargo=None):
    return SimpleNamespace(project_id=project_id, access_level=level, authorized_users=authorized, embargo_until=embargo)


def _user(email, *roles):
    return SimpleNamespace(email=email, roles=list(roles))


DB = _Db([
    _meta(1, "PUBLIC"),
    _meta(2, "RESTRICTED", ["persona.nueva@cgiar.org"]),
    _meta(3, "PRIVATE", ["duena@cgiar.org"]),
])


def test_someone_listed_by_e_mail_sees_the_restricted_dataset_without_any_prior_sign_in():
    assert accessible_project_ids(DB, _user("persona.nueva@cgiar.org", "viewer")) == {1, 2}


def test_the_e_mail_is_compared_whatever_the_capitalisation():
    assert 2 in accessible_project_ids(DB, _user("Persona.Nueva@CGIAR.org", "viewer"))


def test_someone_not_listed_does_not_see_it():
    assert accessible_project_ids(DB, _user("otra@cgiar.org", "viewer")) == {1}


def test_a_private_dataset_is_for_the_people_listed_only():
    assert 3 in accessible_project_ids(DB, _user("duena@cgiar.org", "viewer"))
    assert 3 not in accessible_project_ids(DB, _user("persona.nueva@cgiar.org", "viewer"))


def test_the_team_sees_restricted_ones_and_admins_see_everything():
    assert accessible_project_ids(DB, _user("otra@cgiar.org", "editor")) == {1, 2}
    assert accessible_project_ids(DB, _user("otra@cgiar.org", "admin")) is None


def test_a_person_with_no_e_mail_in_the_token_sees_only_public():
    assert accessible_project_ids(DB, _user(None, "viewer")) == {1}
