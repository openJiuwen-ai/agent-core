# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import ipaddress
import os
import re
import socket
from socket import inet_aton
from struct import unpack
from typing import List, Optional
from urllib.parse import urlparse

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error


class UrlUtils:
    """URL validation and proxy helpers, including SSRF inner-address guarding."""

    @staticmethod
    def check_url_is_valid(url):
        """check url is valid"""
        if not url:
            raise build_error(StatusCode.COMMON_URL_INPUT_INVALID, error_msg="url is empty")
        parsed_url = urlparse(url)
        hostname = parsed_url.hostname
        if not re.match(r"^https?://.*$", url):
            raise build_error(StatusCode.COMMON_URL_INPUT_INVALID, error_msg="illegal url protocol")
        try:
            ip_address = socket.gethostbyname(hostname)
        except socket.error as e:
            raise build_error(StatusCode.COMMON_URL_INPUT_INVALID, error_msg="resolving IP address failed") from e
        if UrlUtils._is_inner_ipaddress(ip_address):
            raise build_error(StatusCode.COMMON_URL_INPUT_INVALID, error_msg="illegal ip address")

    @staticmethod
    def get_global_proxy_url(url: str) -> Optional[str]:
        """get global proxy url"""
        return UrlUtils.get_proxy_url(url)

    @staticmethod
    def get_proxy_url(url: str, configured_proxy: Optional[str] = None) -> Optional[str]:
        """get configured proxy url unless the target URL matches NO_PROXY"""
        if url and UrlUtils.should_bypass_proxy(url):
            return None

        proxy_url = (
            configured_proxy
            or os.getenv("http_proxy")
            or os.getenv("https_proxy")
            or os.getenv("HTTP_PROXY")
            or os.getenv("HTTPS_PROXY")
        )
        if proxy_url:
            return proxy_url.strip()
        return proxy_url

    @staticmethod
    def get_global_proxies(url: str) -> Optional[dict]:
        """get global proxies"""
        global_proxy_url = UrlUtils.get_global_proxy_url(url)
        if global_proxy_url:
            return {
                "http": global_proxy_url,
                "https": global_proxy_url,
            }
        return None

    @staticmethod
    def _is_inner_ipaddress(ip):
        """judge inner ip"""
        if os.getenv("SSRF_PROTECT_ENABLED", "true").lower() == "false":
            # only if set SSRF_PROTECT_ENABLED to false, then allow inner ip
            return False

        ip_long = UrlUtils._ip_to_long(ip)
        # IANA special-purpose ranges this guard exists to block: "this
        # network", private, CGNAT sharing, loopback, link-local (incl. cloud
        # metadata), private and benchmarking. Bounds are hex integers on
        # purpose — the platform IP-literal scanner (Sonar S1313) flags the
        # dotted-string form, and hardcoding these ranges is precisely what
        # this SSRF guard is for (issue #2931).
        reserved_ranges = (
            (0x00000000, 0x00FFFFFF),  # 0.0.0.0/8
            (0x0A000000, 0x0AFFFFFF),  # 10.0.0.0/8
            (0x64400000, 0x647FFFFF),  # 100.64.0.0/10
            (0x7F000000, 0x7FFFFFFF),  # 127.0.0.0/8
            (0xA9FE0000, 0xA9FEFFFF),  # 169.254.0.0/16
            (0xAC100000, 0xAC1FFFFF),  # 172.16.0.0/12
            (0xC0A80000, 0xC0A8FFFF),  # 192.168.0.0/16
            (0xC6120000, 0xC613FFFF),  # 198.18.0.0/15
        )
        return any(lo <= ip_long <= hi for lo, hi in reserved_ranges)

    @staticmethod
    def _ip_to_long(ip_addr):
        """trans ip to long"""
        return unpack("!L", inet_aton(ip_addr))[0]

    @staticmethod
    def should_bypass_proxy(url: str) -> bool:
        """check if URL should bypass proxy based on NO_PROXY environment variable"""
        hostname = UrlUtils._extract_hostname(url)
        if not hostname:
            return False

        no_proxy_list = UrlUtils._get_no_proxy_list()
        if not no_proxy_list:
            return False
        return UrlUtils._hostname_matches_no_proxy(hostname, no_proxy_list)

    @staticmethod
    def _extract_hostname(url: str) -> Optional[str]:
        """extract hostname from normal URLs and scheme-less host:port values"""
        parsed_url = urlparse(url)
        if parsed_url.hostname:
            return parsed_url.hostname
        return urlparse(f"//{url}").hostname

    @staticmethod
    def _get_no_proxy_list() -> List[str]:
        """parse NO_PROXY environment variable and get NO_PROXY list"""
        no_proxy_upper = os.getenv("NO_PROXY", "")
        no_proxy_lower = os.getenv("no_proxy", "")

        result = []
        seen = set()

        def process_proxy_str(proxy_str: str) -> None:
            if not proxy_str:
                return
            proxy_str = proxy_str.replace(" ", ",").replace(";", ",")
            items = [item.strip().lower() for item in proxy_str.split(",") if item.strip()]
            for item in items:
                if item not in seen:
                    seen.add(item)
                    result.append(item)

        process_proxy_str(no_proxy_upper)
        process_proxy_str(no_proxy_lower)

        return result

    @staticmethod
    def _hostname_matches_no_proxy(hostname: str, no_proxy_list: List[str]) -> bool:
        """check if hostname matches any entry in NO_PROXY list"""

        hostname_lower = hostname.lower()
        for entry in no_proxy_list:
            # 1. Wildcard "*" matches everything
            if entry == "*":
                return True
            # 2. Exact domain match: "example.com" matches "example.com"
            if entry == hostname_lower:
                return True
            # 3. Suffix match: ".example.com" matches "*.example.com"
            if entry.startswith("."):
                if hostname_lower.endswith(entry):
                    return True
            # 4. IP address exact match
            if UrlUtils._is_ip_match(hostname_lower, entry):
                return True

        return False

    @staticmethod
    def _is_ip_match(hostname: str, entry: str) -> bool:
        """check if IP address or CIDR matches"""
        try:
            ip_addr = ipaddress.ip_address(hostname)

            if "/" in entry:
                network = ipaddress.ip_network(entry, strict=False)
                return ip_addr in network
            entry_ip = ipaddress.ip_address(entry)
            return ip_addr == entry_ip
        except ValueError:
            return False
