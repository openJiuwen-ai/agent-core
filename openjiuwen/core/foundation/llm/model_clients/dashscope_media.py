# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""DashScope image, speech and video generation, shared by the OpenAI-compatible clients."""

from typing import Any, List, Optional

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ModelError, build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.schema import (
    AudioGenerationResponse,
    ImageGenerationResponse,
    VideoGenerationResponse,
)
from openjiuwen.core.foundation.llm.schema.message import UserMessage
from openjiuwen.core.foundation.llm.utils.provider_error import format_provider_exception


DASHSCOPE_VOICE = frozenset({
    "Cherry", "Serena", "Ethan", "Chelsie", "Momo", "Vivian", "Moon", "Maia", "Kai", "Nofish",
    "Bella", "Jennifer", "Ryan", "Katerina", "Aiden", "Eldric Sage", "Mia", "Mochi", "Bellona",
    "Vincent", "Bunny", "Neil", "Elias", "Arthur", "Nini", "Ebona", "Seren", "Pip", "Stella", "Bodega",
    "Sonrisa", "Alek", "Dolce", "Sohee", "Ono Anna", "Lenn", "Emilien", "Andre", "Radio Gol", "Jada",
    "Dylan", "Li", "Marcus", "Roy", "Peter", "Sunny", "Eric", "Rocky", "Kiki",
})
DASHSCOPE_LANGUAGE_TYPE = frozenset({
    "Auto", "Chinese", "English", "German", "Italian", "Portuguese",
    "Spanish", "Japanese", "Korean", "French", "Russian",
})


class DashScopeMediaMixin:
    """``generate_image``, ``generate_speech`` and ``generate_video`` through the dashscope SDK.

    For subclasses of :class:`BaseModelClient`, whose ``model_config``, ``model_client_config``
    and ``_endpoint_profile_name`` it uses. The calls are made only with the ``dashscope``
    endpoint profile; any other profile gets a ``MODEL_CALL_FAILED`` error.
    """

    async def generate_image(
            self,
            messages: List[UserMessage],
            *,
            model: Optional[str] = None,
            size: Optional[str] = "1664*928",
            negative_prompt: Optional[str] = None,
            n: Optional[int] = 1,
            prompt_extend: bool = True,
            watermark: bool = False,
            seed: int = 0,
            **kwargs
    ) -> ImageGenerationResponse:
        self._require_dashscope_media_profile("generate_image")

        try:
            content_list = self._dashscope_image_content(messages)
            import dashscope
            from dashscope import MultiModalConversation

            api_params = {
                "api_key": self.model_client_config.api_key,
                "model": model or self.model_config.model_name,
                "messages": [{"role": "user", "content": content_list}],
                "result_format": "message",
                "stream": False,
                "size": size,
                "n": n,
                "prompt_extend": prompt_extend,
                "watermark": watermark,
            }
            if negative_prompt:
                api_params["negative_prompt"] = negative_prompt
            if seed is not None:
                api_params["seed"] = seed
            api_params.update(kwargs)

            dashscope.base_http_api_url = self.model_client_config.api_base
            response = MultiModalConversation.call(**api_params)
            self._raise_for_dashscope_response(response, "image generation")

            image_urls = []
            for choice in (getattr(response, "output", None) or {}).get("choices", []):
                content = (choice.get("message") or {}).get("content") or []
                for content_item in content:
                    if isinstance(content_item, dict) and content_item.get("image"):
                        image_urls.append(content_item["image"])
            if not image_urls:
                raise build_error(
                    StatusCode.MODEL_CALL_FAILED,
                    error_msg="No images returned from DashScope API.",
                )
            return ImageGenerationResponse(
                model=api_params["model"],
                images=image_urls,
                created=None,
            )
        except Exception as exc:
            self._raise_dashscope_model_error("image generation", exc)

    async def generate_video(
            self,
            messages: List[UserMessage],
            *,
            img_url: Optional[str] = None,
            audio_url: Optional[str] = None,
            model: Optional[str] = None,
            size: Optional[str] = None,
            resolution: Optional[str] = None,
            duration: Optional[int] = 5,
            prompt_extend: bool = True,
            watermark: bool = False,
            negative_prompt: Optional[str] = None,
            seed: Optional[int] = None,
            **kwargs
    ) -> VideoGenerationResponse:
        self._require_dashscope_media_profile("generate_video")

        try:
            prompt = self._single_user_text(messages, "Video generation")
            if not prompt.strip():
                raise build_error(
                    StatusCode.MODEL_INVOKE_PARAM_ERROR,
                    error_msg="Video generation requires non-empty text content.",
                )
            self._validate_dashscope_video_params(img_url=img_url, size=size, resolution=resolution)
            import dashscope
            from dashscope import VideoSynthesis

            api_params = {
                "api_key": self.model_client_config.api_key,
                "model": model or self.model_config.model_name,
                "prompt": prompt,
                "duration": duration,
                "prompt_extend": prompt_extend,
                "watermark": watermark,
            }
            if img_url:
                api_params["img_url"] = img_url
            if audio_url:
                api_params["audio_url"] = audio_url
            if size:
                api_params["size"] = size
            if resolution:
                api_params["resolution"] = resolution
            if negative_prompt:
                api_params["negative_prompt"] = negative_prompt
            if seed is not None:
                api_params["seed"] = seed
            api_params.update(kwargs)

            dashscope.base_http_api_url = self.model_client_config.api_base
            response = VideoSynthesis.call(**api_params)
            self._raise_for_dashscope_response(response, "video generation")
            output = getattr(response, "output", None) or {}
            video_url = self._get_mapping_or_attr(output, "video_url") or self._get_mapping_or_attr(output, "url")
            if not video_url:
                raise build_error(
                    StatusCode.MODEL_CALL_FAILED,
                    error_msg="No video URL returned from DashScope API.",
                )
            usage = getattr(response, "usage", None) or {}
            video_duration = (
                self._get_mapping_or_attr(usage, "duration")
                or self._get_mapping_or_attr(usage, "output_video_duration")
                or duration
            )
            video_resolution = self._get_mapping_or_attr(usage, "size") or resolution or size
            return VideoGenerationResponse(
                model=api_params["model"],
                video_url=video_url,
                duration=video_duration,
                resolution=video_resolution,
                format="mp4",
            )
        except Exception as exc:
            self._raise_dashscope_model_error("video generation", exc)

    async def generate_speech(
            self,
            messages: List[UserMessage],
            *,
            model: Optional[str] = None,
            voice: Optional[str] = "Cherry",
            language_type: Optional[str] = "Auto",
            **kwargs
    ) -> AudioGenerationResponse:
        self._require_dashscope_media_profile("generate_speech")

        try:
            text = self._single_user_text(messages, "Speech generation")
            if not text.strip():
                raise build_error(
                    StatusCode.MODEL_INVOKE_PARAM_ERROR,
                    error_msg="Speech generation requires non-empty text content.",
                )
            self._validate_dashscope_speech_params(voice=voice, language_type=language_type)
            import dashscope
            from dashscope import MultiModalConversation

            api_params = {
                "api_key": self.model_client_config.api_key,
                "model": model or self.model_config.model_name,
                "text": text,
                "voice": voice,
                "language_type": language_type,
            }
            api_params.update(kwargs)

            dashscope.base_http_api_url = self.model_client_config.api_base
            response = MultiModalConversation.call(**api_params)
            self._raise_for_dashscope_response(response, "speech generation")

            audio_url, audio_data, audio_format = self._extract_dashscope_audio(response)
            if not audio_url and not audio_data:
                raise build_error(
                    StatusCode.MODEL_CALL_FAILED,
                    error_msg="No audio URL or data returned from DashScope API.",
                )
            return AudioGenerationResponse(
                model=api_params["model"],
                audio_url=audio_url,
                audio_data=audio_data,
                format=audio_format,
            )
        except Exception as exc:
            self._raise_dashscope_model_error("speech generation", exc)

    def _require_dashscope_media_profile(self, operation: str) -> None:
        if self._endpoint_profile_name() == "dashscope":
            return
        raise build_error(
            StatusCode.MODEL_CALL_FAILED,
            error_msg=f"{operation} is not supported by OpenAIModelClient for this endpoint_profile.",
        )

    @staticmethod
    def _raise_dashscope_model_error(operation: str, exc: Exception):
        if isinstance(exc, ModelError):
            raise exc
        error_msg = (
            f"Unexpected error during DashScope {operation}: "
            f"{format_provider_exception(exc, include_exc_type=False)}"
        )
        logger.error(error_msg, exc_info=True)
        raise ModelError(
            StatusCode.MODEL_CALL_FAILED,
            msg=error_msg,
            cause=exc,
        ) from exc

    @staticmethod
    def _validate_dashscope_speech_params(*, voice: Optional[str], language_type: Optional[str]) -> None:
        if voice not in DASHSCOPE_VOICE:
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg=f"Unsupported DashScope voice: {voice}.",
            )
        if language_type not in DASHSCOPE_LANGUAGE_TYPE:
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg=f"Unsupported DashScope language_type: {language_type}.",
            )

    @staticmethod
    def _validate_dashscope_video_params(
            *,
            img_url: Optional[str],
            size: Optional[str],
            resolution: Optional[str],
    ) -> None:
        if img_url:
            if size:
                raise build_error(
                    StatusCode.MODEL_INVOKE_PARAM_ERROR,
                    error_msg="Image-to-video generation uses resolution; do not pass size.",
                )
            return
        if resolution:
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg="Text-to-video generation uses size; do not pass resolution.",
            )

    @staticmethod
    def _single_user_message(messages: List[UserMessage], operation: str) -> UserMessage:
        if not messages or len(messages) != 1:
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg=f"{operation} requires exactly one UserMessage.",
            )
        message = messages[0]
        if not isinstance(message, UserMessage):
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg=f"{operation} requires a UserMessage.",
            )
        return message

    @classmethod
    def _single_user_text(cls, messages: List[UserMessage], operation: str) -> str:
        message = cls._single_user_message(messages, operation)
        content = message.content
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            text_parts = []
            for item in content:
                if isinstance(item, str):
                    text_parts.append(item)
                elif isinstance(item, dict) and item.get("text"):
                    text_parts.append(str(item["text"]))
            return "\n".join(text_parts)
        return str(content)

    @classmethod
    def _dashscope_image_content(cls, messages: List[UserMessage]) -> list[dict]:
        message = cls._single_user_message(messages, "Image generation")
        content = message.content
        content_list: list[dict] = []
        image_count = 0
        text_count = 0

        if isinstance(content, str):
            content_list.append({"text": content})
            text_count += 1
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, str):
                    content_list.append({"text": item})
                    text_count += 1
                    continue
                if not isinstance(item, dict):
                    raise build_error(
                        StatusCode.MODEL_INVOKE_PARAM_ERROR,
                        error_msg=f"Content item must be string or dict, but got {type(item).__name__}.",
                    )
                if cls._dashscope_is_text_item(item):
                    content_list.append({"text": item["text"]})
                    text_count += 1
                    continue
                image_value = cls._dashscope_image_value(item)
                if image_value:
                    content_list.append({"image": image_value})
                    image_count += 1
                    continue
                raise build_error(
                    StatusCode.MODEL_INVOKE_PARAM_ERROR,
                    error_msg=(
                        "Content dict must contain a non-empty 'text', 'image', or "
                        f"'image_url' value, but got: {list(item.keys())}"
                    ),
                )
        else:
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg=f"Message content must be string or list, but got {type(content).__name__}.",
            )

        if text_count == 0:
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg="Image generation requires at least one text prompt.",
            )
        if image_count > 3:
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg=f"Image generation supports at most 3 input images, but got {image_count}.",
            )
        return content_list

    @staticmethod
    def _dashscope_is_text_item(item: dict) -> bool:
        keys = set(item)
        if keys == {"text"}:
            return True
        if keys == {"type", "text"} and item.get("type") == "text":
            return True
        if "text" in item:
            raise build_error(
                StatusCode.MODEL_INVOKE_PARAM_ERROR,
                error_msg=f"Content dict with 'text' must not contain extra keys, but got: {list(item.keys())}",
            )
        return False

    @staticmethod
    def _dashscope_image_value(item: dict) -> Optional[str]:
        keys = set(item)
        image_value = item.get("image")
        if "image" in item:
            if keys != {"image"}:
                raise build_error(
                    StatusCode.MODEL_INVOKE_PARAM_ERROR,
                    error_msg=f"Content dict with 'image' must not contain extra keys, but got: {list(item.keys())}",
                )
            if isinstance(image_value, str) and image_value.strip():
                return image_value
            return None

        image_url = item.get("image_url")
        if "image_url" in item:
            allowed_keys = {"image_url"} if "type" not in item else {"type", "image_url"}
            if keys != allowed_keys:
                raise build_error(
                    StatusCode.MODEL_INVOKE_PARAM_ERROR,
                    error_msg=(
                        "Content dict with 'image_url' must not contain extra keys, "
                        f"but got: {list(item.keys())}"
                    ),
                )
            if "type" in item and item.get("type") not in {"image_url", "input_image", "image"}:
                return None
            if isinstance(image_url, str) and image_url.strip():
                return image_url
            if isinstance(image_url, dict):
                url = image_url.get("url")
                if isinstance(url, str) and url.strip():
                    return url
            return None

        if item.get("type") in {"image", "input_image"}:
            if keys != {"type", "url"}:
                raise build_error(
                    StatusCode.MODEL_INVOKE_PARAM_ERROR,
                    error_msg=(
                        "Content dict with image type must contain only 'type' and 'url', "
                        f"but got: {list(item.keys())}"
                    ),
                )
            url = item.get("url")
            if isinstance(url, str) and url.strip():
                return url
        return None

    @classmethod
    def _extract_dashscope_audio(cls, response: Any) -> tuple[Optional[str], Any, Optional[str]]:
        audio_url = None
        audio_data = None
        audio_format = None
        output = getattr(response, "output", None) or {}

        audio = cls._get_mapping_or_attr(output, "audio")
        if audio:
            audio_url = cls._get_mapping_or_attr(audio, "url")
            audio_data = cls._get_mapping_or_attr(audio, "data")
            if isinstance(audio_data, str):
                audio_data = audio_data.encode("utf-8")
            if audio_url:
                lower_url = str(audio_url).lower()
                if lower_url.endswith(".wav"):
                    audio_format = "wav"
                elif lower_url.endswith(".mp3"):
                    audio_format = "mp3"
                elif lower_url.endswith(".pcm"):
                    audio_format = "pcm"

        choices = cls._get_mapping_or_attr(output, "choices") or []
        for choice in choices:
            content = (cls._get_mapping_or_attr(cls._get_mapping_or_attr(choice, "message") or {}, "content") or [])
            for content_item in content:
                if not isinstance(content_item, dict):
                    continue
                audio_url = content_item.get("audio") or content_item.get("audio_url") or audio_url
                audio_data = content_item.get("audio_data") or audio_data
                audio_format = content_item.get("format") or audio_format
        return audio_url, audio_data, audio_format

    @staticmethod
    def _get_mapping_or_attr(value: Any, key: str) -> Any:
        if isinstance(value, dict):
            return value.get(key)
        return getattr(value, key, None)

    @staticmethod
    def _raise_for_dashscope_response(response: Any, operation: str) -> None:
        status_code = getattr(response, "status_code", None)
        if status_code == 200:
            return
        raise build_error(
            StatusCode.MODEL_CALL_FAILED,
            error_msg=(
                f"DashScope {operation} failed. "
                f"HTTP status: {status_code}, "
                f"Error code: {getattr(response, 'code', None)}, "
                f"Error message: {getattr(response, 'message', None)}"
            ),
        )
