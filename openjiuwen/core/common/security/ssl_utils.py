# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import os
import ssl
import stat

from requests.adapters import HTTPAdapter

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error


class SslUtils:
    @staticmethod
    def create_ssl_adapter(verify_switch_env: str, ssl_cert_env: str, trigger_value: list):
        """create ssl adapter"""
        ssl_verify, ssl_cert = SslUtils.get_ssl_config(verify_switch_env, ssl_cert_env, trigger_value)
        if ssl_verify:
            class SSLAdapter(HTTPAdapter):
                def __init__(self, ssl_context, *args, **kwargs):
                    self.ssl_context = ssl_context
                    super().__init__(*args, **kwargs)

                def init_poolmanager(self, *args, **kwargs):
                    kwargs["ssl_context"] = self.ssl_context
                    return super().init_poolmanager(*args, **kwargs)

            ssl_context = SslUtils.create_strict_ssl_context(ssl_cert)
            adapter = SSLAdapter(ssl_context)
            return adapter
        return None

    @staticmethod
    def get_ssl_config(verify_switch_env: str, ssl_cert_env: str, trigger_value: list, url_is_https: bool = True):
        """get ssl config.

        Returns ``(ssl_verify, ssl_cert)``. ``ssl_cert`` may be ``None``, which
        means "verify SSL using the system default trust store" (public-CA
        endpoints work out of the box). When the user sets the cert env var,
        that CA is loaded additively on top of the system store for
        self-signed/internal endpoints. Set the verify-switch env var to a
        trigger value to disable verification entirely.
        """
        if not url_is_https:
            return False, False

        is_ssl_verify_off = SslUtils._bool_env(verify_switch_env, trigger_value)
        ssl_cert = os.getenv(ssl_cert_env)

        if is_ssl_verify_off:
            return False, False
        return True, ssl_cert

    @staticmethod
    def create_strict_ssl_context(ssl_cert: str = None) -> ssl.SSLContext:
        """create strict ssl context.

        Always loads the system default trust store (so public-CA endpoints
        like api.openai.com work out of the box without a custom cert). If
        ``ssl_cert`` is provided, the user CA is loaded *on top* of the default
        trust store (additive, not replacing) — this also covers self-signed
        internal endpoints. When a user cert is given, ``SAFE_CERT_DIR`` must
        be set and the cert path must stay within it (path confinement).
        """
        ctx = ssl.create_default_context()

        ctx.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1 | ssl.OP_NO_SSLv2 | ssl.OP_NO_SSLv3
        ctx.options |= ssl.OP_NO_RENEGOTIATION

        ctx.minimum_version = ssl.TLSVersion.TLSv1_2

        ctx.set_ciphers(
            "ECDHE-ECDSA-AES256-GCM-SHA384:"
            "ECDHE-RSA-AES256-GCM-SHA384:"
            "ECDHE-ECDSA-AES128-GCM-SHA256:"
            "ECDHE-RSA-AES128-GCM-SHA256"
        )

        if ssl_cert:
            if not os.path.isfile(ssl_cert):
                raise build_error(
                    StatusCode.COMMON_SSL_CONTEXT_INIT_FAILED,
                    error_msg="certificate file does not exist"
                )

            real_cert_path = os.path.realpath(ssl_cert)

            safe_cert_dir = os.getenv("SAFE_CERT_DIR")
            if safe_cert_dir:
                safe_prefix = os.path.realpath(safe_cert_dir)
                if not real_cert_path.startswith(safe_prefix + os.sep):
                    raise build_error(
                        StatusCode.COMMON_SSL_CONTEXT_INIT_FAILED,
                        error_msg="certificate path is outside the allowed directory"
                    )
            else:
                raise build_error(
                    StatusCode.COMMON_SSL_CONTEXT_INIT_FAILED,
                    error_msg="SAFE_CERT_DIR is not set"
                )

            SslUtils._secure_load_cert(ctx, real_cert_path)

        return ctx

    @staticmethod
    def _bool_env(name: str, trigger_value: list) -> bool:
        """parse boolean env"""
        return os.getenv(name, "").strip().lower() in trigger_value

    @staticmethod
    def _secure_load_cert(ctx, ssl_cert):
        # os.O_NOFOLLOW / os.O_CLOEXEC are POSIX-only; on Windows os.open
        # accepts O_RDONLY alone, so degrade the missing flags to 0.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        mode = stat.S_IRUSR
        try:
            fd = os.open(ssl_cert, flags, mode)
        except OSError as e:
            raise build_error(
                StatusCode.COMMON_SSL_CONTEXT_INIT_FAILED, error_msg="failed to open certificate file"
            ) from e

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise build_error(
                    StatusCode.COMMON_SSL_CONTEXT_INIT_FAILED, error_msg="file path is invalid")
            if st.st_size == 0 or st.st_size > 1024 * 1024:
                raise build_error(
                    StatusCode.COMMON_SSL_CONTEXT_INIT_FAILED, error_msg="file size is invalid")

            # os.fdopen takes ownership of fd on success. Mark it transferred
            # before reading so an error inside the with block never closes
            # the descriptor a second time.
            with os.fdopen(fd, "rb") as f:
                fd = -1
                ca_pem = f.read()
            if not ca_pem:
                raise build_error(
                    StatusCode.COMMON_SSL_CONTEXT_INIT_FAILED, error_msg="file content is empty")
        except Exception as e:
            if fd != -1:
                os.close(fd)
            raise build_error(
                StatusCode.COMMON_SSL_CONTEXT_INIT_FAILED,
                error_msg="failed to read certificate file"
            ) from e

        ctx.load_verify_locations(cadata=ca_pem.decode("ascii"))
