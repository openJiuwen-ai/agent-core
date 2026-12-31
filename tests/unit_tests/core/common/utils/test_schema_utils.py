# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

from typing import (
    Any,
    Dict,
    List,
)

import pytest
from pydantic import (
    BaseModel,
    Field,
)

from openjiuwen.core.common.exception.errors import ValidationError
from openjiuwen.core.common.utils.schema_utils import SchemaUtils


class UserModel(BaseModel):
    """Test Pydantic model for user data"""
    name: str = Field(default="Anonymous", min_length=1, max_length=50)
    age: int = Field(default=18, ge=0, le=150)
    email: str = Field(default="user@example.com")
    is_active: bool = Field(default=True)
    tags: List[str] = Field(default_factory=lambda: ["new_user"])
    metadata: Dict[str, Any] = Field(default_factory=dict)


@pytest.mark.parametrize("properties", [{}, {"batch": {"type": "string"}}])
def test_typed_additional_properties_keep_measurements(properties):
    schema = {"type": "object", "properties": properties, "additionalProperties": {"type": "number"}}
    data = {"sensor_a": 21.5, "sensor_b": 0}
    if properties:
        data["batch"] = "R1"
    result = SchemaUtils.format_with_schema(data, schema)
    assert result == data
    assert type(result["sensor_b"]) is int


@pytest.mark.parametrize("value", ["3", False, -1, None])
def test_typed_additional_properties_reject_invalid_values_even_on_fallback(value):
    schema = {"type": "object", "additionalProperties": {"type": "number", "minimum": 0}}
    with pytest.raises(ValidationError):
        SchemaUtils.format_with_schema({"sensor": value}, schema)


def test_typed_extras_respect_local_references_and_pattern_properties():
    schema = {
        "type": "object",
        "$defs": {"reading": {"type": "array", "items": {"type": "integer"}}},
        "patternProperties": {"^label_": {"type": "string"}},
        "additionalProperties": {"$ref": "#/$defs/reading"},
    }
    data = {"label_x": "sample", "x": [0, 1]}
    assert SchemaUtils.format_with_schema(data, schema) == data
    with pytest.raises(ValidationError):
        SchemaUtils.format_with_schema({"x": ["bad"]}, schema)


def test_extras_keep_defaults_and_existing_boolean_policy():
    schema = {"type": "object", "properties": {"count": {"type": "integer", "default": 2}}}
    for policy in (True, {}):
        result = SchemaUtils.format_with_schema({"active": False}, {**schema, "additionalProperties": policy})
        assert result == {"count": 2, "active": False}
    with pytest.raises(ValidationError):
        SchemaUtils.format_with_schema({"active": False}, {**schema, "additionalProperties": False})


def test_skip_none_preserves_empty_containers_and_list_positions():
    data = {"items": [None, [], {}, False, 0, ""], "options": {}, "missing": None}
    assert SchemaUtils.remove_none_values(data) == {"items": [[], {}, False, 0, ""], "options": {}}
    assert SchemaUtils.remove_none_values([None]) is None
    assert SchemaUtils.remove_none_values({"missing": None}) is None


def test_skip_none_distinguishes_empty_list_from_omitted_default():
    data = {"name": "test", "tags": []}
    assert SchemaUtils.format_with_schema(data, UserModel, skip_none_value=True)["tags"] == []
    assert SchemaUtils.format_with_schema({"name": "test"}, UserModel, skip_none_value=True)["tags"] == ["new_user"]
    required = {"name": "Jane Doe", "email": "jane@example.com", "age": 25}
    assert SchemaUtils.format_with_schema(required, USER_SCHEMA, skip_none_value=True)["tags"] == ["new_user"]
    with pytest.raises(ValidationError):
        SchemaUtils.format_with_schema({**required, "tags": []}, USER_SCHEMA, skip_none_value=True)


USER_SCHEMA = {
    "type": "object",
    "title": "User",
    "properties": {
        "name": {
            "type": "string",
            "default": "Anonymous",
            "minLength": 1,
            "maxLength": 50,
            "description": "User's name"
        },
        "age": {
            "type": "integer",
            "default": 18,
            "minimum": 0,
            "maximum": 150
        },
        "email": {
            "type": "string",
            "format": "email",
            "default": "user@example.com"
        },
        "is_active": {
            "type": "boolean",
            "default": True
        },
        "tags": {
            "type": "array",
            "items": {
                "type": "string"
            },
            "default": ["new_user"],
            "minItems": 1
        },
        "metadata": {
            "type": "object",
            "default": {},
            "additionalProperties": True
        }
    },
    "required": ["name", "age", "email"]
}


def test_format_with_pydantic_model():
    """Test formatting with Pydantic model"""
    PARTIAL_USER_DATA = {
        "name": "Jane Doe",
        "age": 25
        # Missing email, should use default
    }

    result = SchemaUtils.format_with_schema(PARTIAL_USER_DATA, UserModel)
    assert result["name"] == "Jane Doe"
    assert result["age"] == 25
    assert result["email"] == "user@example.com"  # Default value
    assert result["is_active"] is True  # Default value
    assert result["tags"] == ["new_user"]  # Default value
    assert result["metadata"] == {}  # Default value


def test_format_with_json_schema():
    """Test formatting with JSON Schema"""
    PARTIAL_USER_DATA = {
        "name": "Jane Doe",
        "age": 25
        # Missing email, should use default
    }

    result = SchemaUtils.format_with_schema(PARTIAL_USER_DATA, USER_SCHEMA)

    assert result["name"] == "Jane Doe"
    assert result["age"] == 25
    assert result["email"] == "user@example.com"  # Default value
    assert result["is_active"] is True  # Default value
    assert result["tags"] == ["new_user"]  # Default value


def test_format_none_data():
    """Test formatting with None data"""
    with pytest.raises(ValidationError):
        result = SchemaUtils.format_with_schema(None, UserModel)


def test_format_empty_dict():
    result = SchemaUtils.format_with_schema({}, USER_SCHEMA)
    assert "name" in result
    assert "age" in result
    assert "email" in result


def test_validate_valid_data():
    VALID_USER_DATA = {
        "name": "John Doe",
        "age": 30,
        "email": "john@example.com",
        "is_active": True,
        "tags": ["developer", "premium"],
        "metadata": {"created_at": "2024-01-01"}
    }
    SchemaUtils.validate_with_schema(VALID_USER_DATA, UserModel)
    SchemaUtils.validate_with_schema(VALID_USER_DATA, USER_SCHEMA)


def test_validate_invalidate_date():
    INVALID_USER_DATA = {
        "name": "",  # Empty string, violates minLength
        "age": 200,  # Too high, violates maximum
        "email": "invalid-email"  # Invalid email format
    }
    with pytest.raises(ValidationError):
        SchemaUtils.validate_with_schema(INVALID_USER_DATA, UserModel)

    with pytest.raises(ValidationError):
        SchemaUtils.validate_with_schema(INVALID_USER_DATA, USER_SCHEMA)


def test_get_schema_from_simple_model():
    schema_dict = SchemaUtils.get_schema_dict(UserModel)
    assert "type" in schema_dict
    assert schema_dict["type"] == "object"
    assert "properties" in schema_dict
    assert "name" in schema_dict["properties"]
    assert "age" in schema_dict["properties"]
    name_prop = schema_dict["properties"]["name"]
    assert "default" in name_prop
    assert name_prop["default"] == "Anonymous"


def test_create_model_from_simple_schema():
    model = SchemaUtils.get_schema_class(USER_SCHEMA)
    instance = model(
        name="Test User",
        age=30,
        email="test@example.com"
    )
    assert instance.name == "Test User"
    assert instance.age == 30
    assert instance.email == "test@example.com"
    assert instance.is_active is True


def test_underscore_field_alias_handling():
    """Test that fields with leading underscores are properly handled with aliases.
    
    This tests the fix for underscore-prefixed fields that are not allowed by Pydantic.
    The field should be accessible via a sanitized name while preserving the original
    name through alias for validation/serialization.
    """
    schema_with_underscore = {
        "type": "object",
        "title": "UnderscoreTest",
        "properties": {
            "_id": {
                "type": "integer",
                "description": "Internal ID"
            },
            "_private": {
                "type": "string",
                "default": "secret"
            },
            "name": {
                "type": "string"
            },
            "__dunder": {
                "type": "string",
                "default": "dunder_value"
            }
        },
        "required": ["_id", "name"]
    }
    
    model = SchemaUtils.get_schema_class(schema_with_underscore)
    
    # Create instance using original field names (via alias)
    instance = model(
        **{"_id": 123, "name": "Test", "_private": "my_secret", "__dunder": "test"}
    )
    
    # Access via sanitized names
    assert instance.id == 123
    assert instance.name == "Test"
    assert instance.private == "my_secret"
    assert instance.dunder == "test"
    
    # Test serialization preserves original underscore names
    serialized = instance.model_dump(by_alias=True)
    assert "_id" in serialized
    assert serialized["_id"] == 123
    assert "_private" in serialized
    assert serialized["_private"] == "my_secret"
    assert "__dunder" in serialized
    assert serialized["__dunder"] == "test"
    
    # Test default values work for underscore fields
    instance_with_defaults = model(**{"_id": 456, "name": "Test2"})
    assert instance_with_defaults.private == "secret"
    assert instance_with_defaults.dunder == "dunder_value"


def test_python_type_to_json_type_union_int_float():
    import typing

    assert SchemaUtils._python_type_to_json_type(typing.Union[int, float]) == "number"
    assert SchemaUtils._python_type_to_json_type(float) == "number"
    assert SchemaUtils._python_type_to_json_type(int) == "integer"


def test_number_schema_roundtrip_preserves_type():
    number_schema = {
        "type": "object",
        "properties": {
            "value": {"type": "number"},
        },
        "required": ["value"],
    }

    model = SchemaUtils.get_schema_class(number_schema)
    enhanced = SchemaUtils.get_schema_dict(model)

    assert enhanced["properties"]["value"]["type"] == "number"


def test_format_number_schema_preserves_int():
    number_schema = {
        "type": "object",
        "properties": {
            "value": {"type": "number"},
        },
        "required": ["value"],
    }

    result = SchemaUtils.format_with_schema({"value": 42}, number_schema)
    assert result["value"] == 42
    assert isinstance(result["value"], int)
