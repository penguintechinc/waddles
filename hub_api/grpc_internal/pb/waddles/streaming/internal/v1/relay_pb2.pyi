from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class TestDestinationResult(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    TEST_DESTINATION_RESULT_UNSPECIFIED: _ClassVar[TestDestinationResult]
    TEST_DESTINATION_RESULT_OK: _ClassVar[TestDestinationResult]
    TEST_DESTINATION_RESULT_UNREACHABLE: _ClassVar[TestDestinationResult]
    TEST_DESTINATION_RESULT_AUTH_REJECTED: _ClassVar[TestDestinationResult]
    TEST_DESTINATION_RESULT_KEY_UNAVAILABLE: _ClassVar[TestDestinationResult]
    TEST_DESTINATION_RESULT_TIMEOUT: _ClassVar[TestDestinationResult]
    TEST_DESTINATION_RESULT_NOT_FOUND: _ClassVar[TestDestinationResult]
    TEST_DESTINATION_RESULT_BLOCKED: _ClassVar[TestDestinationResult]
    TEST_DESTINATION_RESULT_KEY_REENTRY_REQUIRED: _ClassVar[TestDestinationResult]

TEST_DESTINATION_RESULT_UNSPECIFIED: TestDestinationResult
TEST_DESTINATION_RESULT_OK: TestDestinationResult
TEST_DESTINATION_RESULT_UNREACHABLE: TestDestinationResult
TEST_DESTINATION_RESULT_AUTH_REJECTED: TestDestinationResult
TEST_DESTINATION_RESULT_KEY_UNAVAILABLE: TestDestinationResult
TEST_DESTINATION_RESULT_TIMEOUT: TestDestinationResult
TEST_DESTINATION_RESULT_NOT_FOUND: TestDestinationResult
TEST_DESTINATION_RESULT_BLOCKED: TestDestinationResult
TEST_DESTINATION_RESULT_KEY_REENTRY_REQUIRED: TestDestinationResult

class TestDestinationRequest(_message.Message):
    __slots__ = ("api_version", "community_uuid", "destination_uuid")
    API_VERSION_FIELD_NUMBER: _ClassVar[int]
    COMMUNITY_UUID_FIELD_NUMBER: _ClassVar[int]
    DESTINATION_UUID_FIELD_NUMBER: _ClassVar[int]
    api_version: str
    community_uuid: str
    destination_uuid: str
    def __init__(
        self,
        api_version: _Optional[str] = ...,
        community_uuid: _Optional[str] = ...,
        destination_uuid: _Optional[str] = ...,
    ) -> None: ...

class TestDestinationResponse(_message.Message):
    __slots__ = ("result_code", "message")
    RESULT_CODE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    result_code: TestDestinationResult
    message: str
    def __init__(
        self,
        result_code: _Optional[_Union[TestDestinationResult, str]] = ...,
        message: _Optional[str] = ...,
    ) -> None: ...
