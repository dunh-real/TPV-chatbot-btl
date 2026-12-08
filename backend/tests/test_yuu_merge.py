"""Selected yuu improvements preserve local strict BE behavior."""
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import Column,Integer,MetaData,Table,Text
from app.core.config import Settings
from app.db.routing_repository import routing_values,result_columns


@pytest.mark.parametrize('value,expected',[('release',False),('prod',False),('production',False),
    ('dev',True),('development',True),('debug',True),('false',False),('0',False),('true',True)])
def test_debug_environment_aliases(value,expected):
    assert Settings(_env_file=None,debug=value).debug is expected


def test_unknown_debug_is_rejected():
    with pytest.raises(ValidationError):Settings(_env_file=None,debug='typo')


@pytest.mark.parametrize('payload,document',[('SuggestionJson','KnowledgeDocumentId'),('RoutingJson','DocumentId')])
def test_only_known_routing_aliases_are_adapted(payload,document):
    table=Table('routing',MetaData(),Column(payload,Text),Column(document,Integer),Column('TenantId',Integer))
    values=routing_values(table,{'SuggestionJson':'{}','KnowledgeDocumentId':17,'TenantId':2})
    assert values=={payload:'{}',document:17,'TenantId':2}
    with pytest.raises(HTTPException):routing_values(table,{'SuggestionJson':'{}','MissingRequired':1})


def test_missing_payload_column_fails_closed():
    with pytest.raises(HTTPException):result_columns(Table('routing',MetaData(),Column('Id',Integer)))
