# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import typing
from typing import Any, Optional, Type, Union, Dict, List, get_type_hints
from copy import deepcopy
from functools import lru_cache
from jsonschema import validate as jsonschema_validate, ValidationError as JsonSchemaValidationError
from jsonschema.validators import extend, validator_for
from pydantic import BaseModel, create_model, Field, ConfigDict
from pydantic.fields import FieldInfo

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ValidationError, build_error


@lru_cache
def _normalized_input_validator(validator_class):
    """Honor the binary and nullable types emitted by CallableSchemaExtractor."""
    def for_tool_input(keyword):
        validate = validator_class.VALIDATORS[keyword]

        def validate_value(validator, constraint, value, schema):
            if value is None and schema.get("nullable") is True:
                return
            if keyword == "type" and isinstance(value, bytes):
                if constraint == "string" and schema.get("format") == "binary":
                    return
            yield from validate(validator, constraint, value, schema)

        return validate_value

    # Older drafts do not define const. Keep the selected draft's keyword set.
    keywords = {
        key: for_tool_input(key) for key in ("type", "enum", "const") if key in validator_class.VALIDATORS
    }
    # Python tools can supply tuples for array arguments. Array keywords such
    # as items must see them too, including when the tuple occurs inside a union.
    original_types = validator_class.TYPE_CHECKER
    input_types = original_types.redefine(
        "array", lambda _, value: isinstance(value, tuple) or original_types.is_type(value, "array")
    )
    return extend(validator_class, keywords, type_checker=input_types)


def _allowed_value_error(errors):
    """Combinators report failing branch constraints in the error context."""
    for error in errors:
        if error.validator in ("enum", "const"):
            return error
        nested = _allowed_value_error(error.context)
        if nested is not None:
            return nested
    return None


class SchemaUtils:
    """
    Schema utility class for handling JSON Schema and Pydantic model conversions,
    data formatting, and validation.

    This class provides bidirectional conversion between JSON Schema dictionaries
    and Pydantic models, along with data formatting and validation capabilities.
    """

    @staticmethod
    def format_with_schema(data: Any,
                           schema: Union[Dict[str, Any], Type[BaseModel]],
                           *,
                           skip_none_value: bool = False,
                           skip_validate: bool = False) -> Any:
        """
        Format data according to the provided schema, filling in default values.

        Args:
            data: The data to be formatted
            schema: Either a JSON Schema dictionary or a Pydantic BaseModel class
            skip_none_value: Skip none value of data
            skip_validate: Skip validate of data

        Returns:
            Formatted data with default values populated

        Raises:
            ValidationError: If data cannot be formatted according to the schema
        """
        try:
            new_data = SchemaUtils.remove_none_values(data) if skip_none_value else data

            if isinstance(schema, dict) and not skip_validate:
                return SchemaUtils._validate_dict_schema(new_data, schema, format_result=True)

            # First validate the data
            if not skip_validate:
                SchemaUtils.validate_with_schema(new_data, schema)

            # Get the appropriate model
            if isinstance(schema, dict):
                model = SchemaUtils.get_schema_class(schema)
            else:
                model = schema

            # Format the data using the model
            return SchemaUtils._format_data(new_data, model)
        except ValidationError as e:
            raise e
        except Exception as e:
            # Wrap the exception in a custom business exception
            raise build_error(StatusCode.SCHEMA_FORMAT_INVALID, cause=e, reason=str(e), data=data) from e

    @staticmethod
    def remove_none_values(data: Any) -> Any:
        """
            Recursively remove None values from a data structure.

            This method traverses through dictionaries and lists, removing any None values
            while preserving the structure for non-None values. This is useful when
            validating data against schemas where None values should be treated as
            "not provided" rather than explicit null values. Explicitly empty
            containers are values; containers emptied by filtering still collapse to None.

            Args:
                data: The input data to clean. Can be of any type including dict, list,
                      str, int, float, bool, or None.

            Returns:
                The cleaned data structure with None values removed. The return types are:
                - None if input is None
                - Dict without None values (or None if all values were None)
                - List without None values (or None if all items were None)
                - Original value for basic types (str, int, float, bool)
                - String representation for other types, or None if conversion fails
        """
        if data is None:
            return None

        if isinstance(data, dict):
            cleaned_dict = {}
            for key, value in data.items():
                cleaned_value = SchemaUtils.remove_none_values(value)
                if cleaned_value is not None:
                    cleaned_dict[key] = cleaned_value
            return cleaned_dict if cleaned_dict or not data else None

        elif isinstance(data, list):
            cleaned_list = []
            for item in data:
                cleaned_item = SchemaUtils.remove_none_values(item)
                if cleaned_item is not None:
                    cleaned_list.append(cleaned_item)
            return cleaned_list if cleaned_list or not data else None

        elif isinstance(data, (str, int, float, bool)):
            return data

        else:
            try:
                return str(data)
            except Exception:
                return None

    @staticmethod
    def validate_with_schema(data: Any, schema: Union[Dict[str, Any], Type[BaseModel]]) -> None:
        """
        Validate data against the provided schema.

        Args:
            data: The data to be validated
            schema: Either a JSON Schema dictionary or a Pydantic BaseModel class

        Raises:
            ValidationError: If data fails pydantic validation or jsonschema validation
        """
        if isinstance(schema, dict):
            SchemaUtils._validate_dict_schema(data, schema, format_result=False)
            return
        try:
            schema.model_validate(data)
        except Exception as e:
            raise build_error(StatusCode.SCHEMA_VALIDATE_INVALID, cause=e, reason=str(e), data=data)

    @staticmethod
    def _validate_dict_schema(data: Any, schema: dict, *, format_result: bool) -> Optional[dict]:
        try:
            model = None
            try:
                jsonschema_validate(data, schema)
            except JsonSchemaValidationError:
                # Preserve the existing opportunity to coerce values or fill defaults.
                model = SchemaUtils.get_schema_class(schema)
                instance = model.model_validate(data)
                SchemaUtils._checked_dict_values(data, schema, instance)
            if not format_result:
                return None

            # Validate before copying, then check the actual values returned by
            # formatting (a schema default or a Python object's copy can change them).
            try:
                if model is None:
                    model = SchemaUtils.get_schema_class(schema)
                instance = model() if data is None else model.model_validate(deepcopy(data))
            except Exception as e:
                raise build_error(StatusCode.SCHEMA_FORMAT_INVALID, cause=e, reason=str(e), data=data) from e
            return SchemaUtils._checked_dict_values(data, schema, instance)
        except ValidationError:
            raise
        except Exception as e:
            raise build_error(StatusCode.SCHEMA_VALIDATE_INVALID, cause=e, reason=str(e), data=data) from e

    @staticmethod
    def _checked_dict_values(data: Any, schema: dict, instance: BaseModel) -> dict:
        formatted = instance.model_dump(by_alias=True)
        if schema.get("type", "object") == "object":
            # Serialized aliases and explicit defaults are part of the input
            # contract. Unset optional fields get a synthetic None during formatting.
            properties = schema.get("properties", {})
            supplied = instance.model_dump(by_alias=True, exclude_unset=True)
            raw = data if isinstance(data, dict) else {}
            extras = {key: value for key, value in raw.items() if key not in type(instance).model_fields}
            candidate = {
                **extras,
                **{key: value for key, value in formatted.items() if "default" in properties.get(key, {})},
                **supplied,
            }
        else:
            candidate = formatted["value"]

        # Other validation failures can describe Python-native arguments accepted
        # by the formatter. Enums and constants still constrain the resulting value.
        validator = _normalized_input_validator(validator_for(schema))(schema)
        error = _allowed_value_error(validator.iter_errors(candidate))
        if error is not None:
            raise error
        return formatted

    @staticmethod
    def get_schema_dict(schema: Type[BaseModel]) -> Optional[Dict[str, Any]]:
        """
        Convert a Pydantic model to a JSON Schema dictionary.

        Args:
            schema: A Pydantic BaseModel class

        Returns:
            JSON Schema dictionary representation of the model
        """
        if schema is None:
            return None
        # Get the basic JSON schema from pydantic
        schema_dict = schema.model_json_schema()

        # Enhance with additional information
        schema_dict = SchemaUtils._enhance_schema_dict(schema_dict, schema)

        return schema_dict

    @staticmethod
    def get_schema_class(schema_dict: Dict[str, Any]) -> Optional[Type[BaseModel]]:
        """
        Convert a JSON Schema dictionary to a Pydantic model.

        Args:
            schema_dict: JSON Schema dictionary

        Returns:
            Pydantic BaseModel class generated from the schema
        """
        if schema_dict is None:
            return None
        return SchemaUtils._create_model_from_schema(schema_dict)

    @staticmethod
    def _format_data(data: Any, model: Type[BaseModel]) -> Any:
        """
        Internal method to format data using a Pydantic model.

        Args:
            data: The data to format
            model: Pydantic model to use for formatting

        Returns:
            Formatted data with defaults filled in
        """
        result = deepcopy(data)

        # Handle None data
        if result is None:
            instance = model()
            return instance.model_dump(exclude_unset=False, by_alias=True)

        # Validate and format using the model
        instance = model.model_validate(result)
        final_result = instance.model_dump(exclude_unset=False, by_alias=True)

        return final_result

    @staticmethod
    def _create_model_from_schema(schema_dict: Dict[str, Any]) -> Type[BaseModel]:
        """
        Create a Pydantic model from a JSON Schema dictionary.

        Args:
            schema_dict: JSON Schema dictionary

        Returns:
            Dynamic Pydantic model class
        """
        schema_type = schema_dict.get("type", "object")

        # Handle non-object types by creating a wrapper model
        if schema_type != "object":
            return SchemaUtils._create_wrapper_model(schema_dict)

        # Extract properties and required fields
        properties = schema_dict.get("properties", {})
        required = schema_dict.get("required", [])
        additional_properties = schema_dict.get("additionalProperties", False)
        extra_config = "ignore"
        if additional_properties is True:
            extra_config = "allow"
        elif additional_properties is False:
            extra_config = "forbid"
        else:
            extra_config = 'ignore'

        # Build field definitions
        field_definitions = {}

        for field_name, field_schema in properties.items():
            field_type = SchemaUtils._convert_schema_to_type(field_schema)
            # A nullable field still has to be present when it is required.
            if field_name not in required or field_schema.get("nullable") is True:
                field_type = typing.Optional[field_type]
            
            # Handle field names with leading underscores (not allowed by Pydantic)
            # Pass alias directly to Field constructor instead of mutating after creation
            if field_name.startswith('_'):
                # Create a sanitized field name by removing leading underscores
                sanitized_name = field_name.lstrip('_')
                # If sanitized name is empty or conflicts, use a prefix
                if not sanitized_name or sanitized_name in properties:
                    sanitized_name = f"field{field_name}"
                
                # Create FieldInfo with alias passed to constructor (not mutated after)
                field_config = SchemaUtils._convert_schema_to_field(
                    field_schema, 
                    field_name in required,
                    alias=field_name,
                    serialization_alias=field_name
                )
                field_definitions[sanitized_name] = (field_type, field_config)
            else:
                field_config = SchemaUtils._convert_schema_to_field(field_schema, field_name in required)
                field_definitions[field_name] = (field_type, field_config)

            # Handle numeric fields with empty string default
            if field_schema.get("type") in ("integer", "number") and field_config.default == "":
                field_config.default = None

        # Configure model behavior
        config = ConfigDict(
            extra=extra_config,
            validate_default=True,  # Validate default values
            populate_by_name=True,  # Allow population by both field name and alias
            json_schema_extra={"schema": schema_dict}  # Preserve original schema
        )

        # Create the dynamic model
        model_name = schema_dict.get("title", "DynamicModel")
        model = create_model(
            model_name,
            __config__=config,
            **field_definitions
        )

        return model

    @staticmethod
    def _create_wrapper_model(schema_dict: Dict[str, Any]) -> Type[BaseModel]:
        """
        Create a wrapper model for non-object schema types.

        Args:
            schema_dict: JSON Schema dictionary for a non-object type

        Returns:
            Pydantic model that wraps the value in a 'value' field
        """
        value_type = SchemaUtils._convert_schema_to_type(schema_dict)
        default_value = schema_dict.get("default")

        return create_model(
            "WrapperModel",
            value=(value_type, Field(default=default_value)),
            __config__=ConfigDict(extra="ignore")
        )

    @staticmethod
    def _convert_schema_to_type(schema: Dict[str, Any]) -> Any:
        """
        Convert JSON Schema type definition to Python type.

        Args:
            schema: JSON Schema fragment containing type information

        Returns:
            Python type or typing construct
        """
        schema_type = schema.get("type")

        # Infer type if not explicitly specified
        if not schema_type:
            if "properties" in schema:
                return Dict[str, Any]
            elif "items" in schema:
                return List[Any]
            else:
                return Any

        # Handle union types (multiple allowed types)
        if isinstance(schema_type, list):
            types = []
            has_null = False

            # Process each type in the union
            for t in schema_type:
                if t == "null":
                    has_null = True
                else:
                    types.append(SchemaUtils._single_type_to_python(t))

            if not types:
                return Any

            # Create union type
            union_type = typing.Union[tuple(types)] if len(types) > 1 else types[0]

            # Handle optional types (union with None)
            if has_null:
                return typing.Optional[union_type]
            else:
                return union_type

        # Single type
        return SchemaUtils._single_type_to_python(schema_type)

    @staticmethod
    def _single_type_to_python(schema_type: str) -> Any:
        """
        Convert a single JSON Schema type to Python type.

        Args:
            schema_type: JSON Schema type string

        Returns:
            Corresponding Python type
        """
        type_mapping = {
            "string": str,
            "integer": int,
            "number": typing.Union[int, float],
            "boolean": bool,
            "array": List,
            "object": Dict,
            "null": type(None),
            "any": Any
        }

        return type_mapping.get(schema_type, Any)

    @staticmethod
    def _convert_schema_to_field(schema: Dict[str, Any], required: bool = False, 
                                  alias: Optional[str] = None, 
                                  serialization_alias: Optional[str] = None) -> FieldInfo:
        """
        Convert JSON Schema field definition to Pydantic Field configuration.

        Args:
            schema: JSON Schema field definition
            required: Whether the field is required
            alias: Alias for the field name (for validation/input)
            serialization_alias: Alias for serialization (output)

        Returns:
            Pydantic FieldInfo configuration
        """
        field_kwargs = {}

        # Basic field properties
        if "default" in schema:
            field_kwargs["default"] = schema["default"]
        elif not required:
            field_kwargs["default"] = None

        if "title" in schema:
            field_kwargs["title"] = schema["title"]
        if "description" in schema:
            field_kwargs["description"] = schema["description"]

        # Add alias parameters if provided
        if alias is not None:
            field_kwargs["alias"] = alias
        if serialization_alias is not None:
            field_kwargs["serialization_alias"] = serialization_alias

        schema_extra = {key: schema[key] for key in ("enum", "const", "nullable") if key in schema}
        if schema_extra:
            field_kwargs["json_schema_extra"] = schema_extra

        # String-specific constraints
        if schema.get("type") == "string":
            if "minLength" in schema:
                field_kwargs["min_length"] = schema["minLength"]
            if "maxLength" in schema:
                field_kwargs["max_length"] = schema["maxLength"]
            if "pattern" in schema:
                field_kwargs["pattern"] = schema["pattern"]
            if "format" in schema:
                if schema["format"] == "email":
                    return Field(**field_kwargs, email=True)
                elif schema["format"] == "uri":
                    return Field(**field_kwargs, url=True)

        # Numeric-specific constraints
        elif schema.get("type") in ["integer", "number"]:
            if "minimum" in schema:
                field_kwargs["ge"] = schema["minimum"]
            if "maximum" in schema:
                field_kwargs["le"] = schema["maximum"]
            if "exclusiveMinimum" in schema:
                field_kwargs["gt"] = schema["exclusiveMinimum"]
            if "exclusiveMaximum" in schema:
                field_kwargs["lt"] = schema["exclusiveMaximum"]
            if "multipleOf" in schema:
                field_kwargs["multiple_of"] = schema["multipleOf"]

        # Array-specific constraints
        elif schema.get("type") == "array":
            if "minItems" in schema:
                field_kwargs["min_length"] = schema["minItems"]
            if "maxItems" in schema:
                field_kwargs["max_length"] = schema["maxItems"]
            if "uniqueItems" in schema:
                field_kwargs["unique_items"] = schema["uniqueItems"]

            # Handle array item type
            if "items" in schema:
                items_schema = schema["items"]
                if isinstance(items_schema, dict):
                    items_type = SchemaUtils._convert_schema_to_type(items_schema)
                    field_kwargs["annotation"] = List[items_type]

        return Field(**field_kwargs)

    @staticmethod
    def _enhance_schema_dict(schema_dict: Dict[str, Any], model: Type[BaseModel]) -> Dict[str, Any]:
        """
        Enhance JSON Schema dictionary with additional information from Pydantic model.

        Args:
            schema_dict: Base JSON schema from pydantic
            model: Source Pydantic model

        Returns:
            Enhanced JSON schema with default values and type information
        """
        enhanced = deepcopy(schema_dict)

        # Enhance field definitions with model information
        if "properties" in enhanced:
            model_fields = model.model_fields
            for field_name, field_schema in enhanced["properties"].items():
                if field_name in model_fields:
                    field_info = model_fields[field_name]

                    # Add default value if available
                    if field_info.default is not None:
                        field_schema["default"] = field_info.default

                    # Add type information if missing
                    if "type" not in field_schema:
                        field_schema["type"] = SchemaUtils._python_type_to_json_type(field_info.annotation)

        return enhanced

    @staticmethod
    def _python_type_to_json_type(python_type: Any) -> Union[str, List[str]]:
        """
        Convert Python type to JSON Schema type string.

        Args:
            python_type: Python type or typing construct

        Returns:
            JSON Schema type string or list of type strings
        """
        origin = typing.get_origin(python_type)
        if origin is typing.Union:
            union_args = {arg for arg in typing.get_args(python_type) if arg is not type(None)}
            if union_args == {int, float}:
                return "number"

        type_str = str(python_type)

        # Map Python types to JSON Schema types
        if "str" in type_str:
            return "string"
        elif "int" in type_str:
            return "integer"
        elif "float" in type_str or "Decimal" in type_str:
            return "number"
        elif "bool" in type_str:
            return "boolean"
        elif "list" in type_str or "List" in type_str:
            return "array"
        elif "dict" in type_str or "Dict" in type_str:
            return "object"
        elif "None" in type_str or "NoneType" in type_str:
            return "null"
        elif "Any" in type_str:
            # Any type accepts all JSON types
            return ["string", "integer", "number", "boolean", "array", "object", "null"]
        else:
            # Default to string for unknown types
            return "string"
