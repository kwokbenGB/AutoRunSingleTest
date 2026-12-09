from pathlib import Path
from copy import deepcopy
import random
import re

import openpyxl

from config.region.RegionSourceInfo import RegionSourceInfo
from utils.file_OS_util import read_yaml_file
from utils.working_dir import working_dir
from utils.OS_command_util import adb_shell_run


_DVBT_BANDWIDTH_BITS = {
    5: 0x01,
    6: 0x02,
    7: 0x03,
    8: 0x04,
}
_ISDBT_BANDWIDTH_BITS = {
    5: 0x10,
    6: 0x20,
    7: 0x30,
    8: 0x40,
}
_DVBT2_BANDWIDTH_CODES = {
    5: 1,
    6: 2,
    7: 3,
    8: 4,
}


def _resolve_frequency_bandwidth(bandwidth, frequency_khz: int) -> int:
    if isinstance(bandwidth, int):
        return bandwidth
    if isinstance(bandwidth, dict):
        band = "VHF" if frequency_khz < 300000 else "UHF"
        value = bandwidth.get(band)
        if isinstance(value, int):
            return value
    raise ValueError(f"无法确定频点 {frequency_khz}kHz 对应的带宽: {bandwidth}")


def _build_terrestrial_modulation_parameters(standard: str, bandwidth: int) -> dict:
    normalized_standard = str(standard or "").strip().upper()
    if normalized_standard in {"DVB-T", "DVB-T/H"}:
        try:
            bandwidth_bits = _DVBT_BANDWIDTH_BITS[bandwidth]
        except KeyError as exc:
            raise ValueError(f"DVB-T 不支持的带宽: {bandwidth}MHz") from exc
        return {
            "ModType": 9,
            "ParXtra0": 6,
            "ParXtra1": 0x00432430 | bandwidth_bits,
            "ParXtra2": 0,
        }

    if normalized_standard == "ISDB-T":
        try:
            bandwidth_bits = _ISDBT_BANDWIDTH_BITS[bandwidth]
        except KeyError as exc:
            raise ValueError(f"ISDB-T 不支持的带宽: {bandwidth}MHz") from exc
        return {
            "ModType": 12,
            "ParXtra0": 0x0000010D | bandwidth_bits,
            "ParXtra1": 0,
            "ParXtra2": 0,
        }

    return {}


def _normalize_dtv_standard(standard: str) -> str:
    normalized = str(standard or "").strip().upper()
    if normalized == "DVB-T/H":
        return "DVB-T"
    return normalized


def _infer_bitstream_standard(bitstream: dict) -> str:
    explicit_standard = bitstream.get("standard") or bitstream.get("TV_standard")
    if explicit_standard:
        return _normalize_dtv_standard(explicit_standard)

    handler = str(bitstream.get("handler", "")).strip().lower()
    if handler == "dvbt2":
        return "DVB-T2"
    if handler == "isdbt":
        return "ISDB-T"

    mod_type = bitstream.get("ModType")
    if mod_type is None:
        raise ValueError("bitstream 缺少 standard、handler 或 ModType，无法判断制式")
    mod_type = int(mod_type, 0) if isinstance(mod_type, str) else int(mod_type)

    if mod_type == 8:
        par_xtra0 = bitstream.get("ParXtra0", 0)
        par_xtra0 = int(par_xtra0, 0) if isinstance(par_xtra0, str) else int(par_xtra0)
        return "ATSC-C" if (par_xtra0 & 0x0F) == 3 else "DVB-C"

    standard_by_mod_type = {
        9: "DVB-T",
        10: "ATSC",
        11: "DVB-T2",
        12: "ISDB-T",
        48: "DTMB",
    }
    try:
        return standard_by_mod_type[mod_type]
    except KeyError as exc:
        raise ValueError(f"无法根据 ModType={mod_type} 判断 bitstream 制式") from exc


def get_device_info() -> dict[str, str]:
    ref_base = ""
    fingerprint = adb_shell_run("adb shell getprop | grep ro.build.fingerprint").stdout
    fingerprint_value = fingerprint.split(":", 1)[1].strip().strip("[]")
    parts = [p.strip() for p in fingerprint_value.split("/") if p.strip()]
    brand = parts[0] if len(parts) > 0 else ""
    white_name = parts[1] if len(parts) > 1 else fingerprint_value
    device = parts[2].split(":", 1)[0] if len(parts) > 2 else ""

    white_name_upper = white_name.upper()
    resolution_type = "2K" if "2K" in white_name_upper else "4K"

    # Support suffixes like ATV5 / ATV5_1 / ATV3_2 / ATV2_1.
    # If suffix is missing or unknown, default to Ref2.
    match = re.search(r"ATV([235])(?:_?\w+)?$", white_name_upper)
    if match and match.group(1) == "5":
        ref_base = "Ref5"
    elif match and match.group(1) == "3":
        ref_base = "Ref3"
    elif match and match.group(1) == "2":
        ref_base = "Ref2"
    elif match and match.group(1) == "6":
        ref_base = "Ref6"
    else:
        ref_base = "Ref2"

    return {
        "Brand": brand,
        "Device": device,
        "Product": white_name,
        "resolution_type": resolution_type,
        "ref_base": ref_base,
        "reference": f"{ref_base}_{resolution_type}",
    }


def read_whitelist_data(sheet_name):
    excel_path = Path(working_dir) / "resource" / "xlsx" / "Expressluck_whitelist.xlsx"

    workbook = openpyxl.load_workbook(excel_path, data_only=True)
    if sheet_name not in workbook.sheetnames:
        raise ValueError(f"sheet not found: {sheet_name}")

    ws = workbook[sheet_name]
    brand_whitelist_map = {}
    current_customer = None
    current_whitelist = {}

    def flush_current_customer():
        product = current_whitelist.get("Product")
        if not product:
            return
        brand_whitelist_map[product] = dict(current_whitelist)

    for row in ws.iter_rows(min_row=2, values_only=True):
        row_customer = str(row[1]).strip() if row[1] else None
        row_name = str(row[2]).strip() if row[2] else None
        row_value = str(row[3]).strip() if row[3] else None

        if row_customer:
            if current_customer is not None:
                flush_current_customer()
            current_customer = row_customer
            current_whitelist = {}

        if row_name and row_value:
            current_whitelist[row_name] = row_value

    if current_customer is not None:
        flush_current_customer()

    return brand_whitelist_map

def read_country_info(country_name):
    country_info = RegionSourceInfo[country_name]
    return {
        "TV_standard": country_info["TV_standard"],
        "region": country_info["region"],
        "TV_source": country_info["TV_source"],
        "TV_input": country_info["TV_input"]
    }


def read_dtv_country_frequency_info(country_name: str) -> dict:
    """根据中文国名读取对应的 DTV 频点和带宽配置。

    Args:
        country_name: ``config/sw_info/country.yaml`` 中的中文国名。

    Returns:
        包含英文国名和候选 profile 的字典。每个 profile 包含：
        ``profile``、``handler``、``bandwidth``、``frequencies_khz``、
        ``frequency_rules_khz``。
        一个国家如果存在多个候选 profile，会全部返回，由调用方根据实际
        频点来源或平台要求选择，避免静默使用错误配置。

    Raises:
        KeyError: 中文国名不存在，或英文国名没有频点配置。
        ValueError: 国家配置或 profile 配置格式不正确。
    """
    country_map = read_yaml_file(
        f"{working_dir}/config/sw_info/country.yaml"
    )
    try:
        english_country = country_map[country_name]
    except KeyError as exc:
        raise KeyError(f"country.yaml 中不存在中文国名: {country_name}") from exc

    frequency_config = read_yaml_file(
        f"{working_dir}/config/bitstream/dtv_country_frequencies.yaml"
    )
    country_config = frequency_config.get("countries", {}).get(english_country)
    if not country_config:
        raise KeyError(
            f"dtv_country_frequencies.yaml 中不存在国家配置: {english_country}"
        )

    profile_names = country_config.get("profiles")
    if profile_names is None:
        profile_name = country_config.get("profile")
        profile_names = [profile_name] if profile_name else []
    if not profile_names or not all(isinstance(name, str) for name in profile_names):
        raise ValueError(f"国家 {english_country} 的 profile 配置无效: {country_config}")

    profiles = frequency_config.get("profiles", {})
    result_profiles = []
    for profile_name in profile_names:
        profile = profiles.get(profile_name)
        if not profile:
            raise KeyError(
                f"国家 {english_country} 引用了不存在的 profile: {profile_name}"
            )

        result_profiles.append({
            "profile": profile_name,
            "standard": profile.get("standard"),
            "handler": profile.get("handler"),
            "bandwidth": profile.get("bandwidth"),
            "frequencies_khz": profile.get("frequencies_khz", []),
            "frequency_rules_khz": profile.get("frequency_rules_khz", []),
        })

    return {
        "country": english_country,
        "profiles": result_profiles,
    }


def select_random_dtv_country_frequencies(country_name: str) -> dict:
    """从国家 DTV 配置的低、中、高频段中各随机选择一个频点。

    规则频点会按起点、终点和步长展开，再与不规则频点合并、去重和排序。
    规则的 ``step_khz`` 同时用于确定该频点的信道带宽。DVB-T 和
    ISDB-T profile 会根据带宽生成对应的 ``ModType`` 和 ``ParXtra`` 参数。
    排序后的候选频点按数量划分为三个连续区间，避免频谱空档造成某个区间
    没有可选频点。存在多个 profile 时，每个 profile 都会独立选取三个频点。
    """
    country_info = read_dtv_country_frequency_info(country_name)
    selected_profiles = []

    for profile in country_info["profiles"]:
        frequency_bandwidths = {}
        for frequency in profile.get("frequencies_khz", []):
            frequency_bandwidths[frequency] = _resolve_frequency_bandwidth(
                profile.get("bandwidth"), frequency
            )

        for rule in profile.get("frequency_rules_khz", []):
            start = rule["start_khz"]
            end = rule["end_khz"]
            step = rule["step_khz"]
            if step <= 0 or start > end:
                raise ValueError(
                    f"profile {profile['profile']} 的频点规则无效: {rule}"
                )
            if step % 1000 != 0:
                raise ValueError(
                    f"profile {profile['profile']} 的 step_khz 无法转换为 MHz: {step}"
                )
            bandwidth = step // 1000
            for frequency in range(start, end + 1, step):
                frequency_bandwidths[frequency] = bandwidth

        sorted_frequencies = sorted(frequency_bandwidths)
        if len(sorted_frequencies) < 3:
            raise ValueError(
                f"profile {profile['profile']} 至少需要 3 个有效频点，"
                f"当前只有 {len(sorted_frequencies)} 个"
            )

        quotient, remainder = divmod(len(sorted_frequencies), 3)
        sizes = [quotient + (index < remainder) for index in range(3)]
        low_end = sizes[0]
        mid_end = low_end + sizes[1]
        frequency_groups = (
            sorted_frequencies[:low_end],
            sorted_frequencies[low_end:mid_end],
            sorted_frequencies[mid_end:],
        )

        selected_frequencies = {
            "low": random.choice(frequency_groups[0]),
            "mid": random.choice(frequency_groups[1]),
            "high": random.choice(frequency_groups[2]),
        }
        selected_channels = {}
        for band_name, frequency in selected_frequencies.items():
            bandwidth = frequency_bandwidths[frequency]
            selected_channels[band_name] = {
                "freq": frequency,
                "step_khz": bandwidth * 1000,
                "bandwidth": bandwidth,
                "handler": profile["handler"],
                **_build_terrestrial_modulation_parameters(
                    profile.get("standard"), bandwidth
                ),
            }

        selected_profiles.append({
            "profile": profile["profile"],
            "standard": profile.get("standard"),
            "handler": profile["handler"],
            "bandwidth": profile["bandwidth"],
            "selected_frequencies_khz": selected_frequencies,
            "selected_channels": selected_channels,
        })

    return {
        "country": country_info["country"],
        "profiles": selected_profiles,
    }


def build_country_dtv_bitstreams(country_name: str, bitstream: dict) -> dict[str, dict]:
    """将国家的低、中、高随机频点参数分别合并到码流配置中。

    ``bitstream`` 是从 ``config/bitstream/bitstream.yaml`` 的地区配置中
    取出的单个制式配置。方法会根据其 handler、ModType 等字段识别制式，
    再从国家频点配置中选择同制式 profile。返回的 low、mid、high 均为
    独立深拷贝，不会修改调用方传入的原始字典。
    """
    if not isinstance(bitstream, dict) or not bitstream:
        raise ValueError("bitstream 必须是非空字典")

    standard = _infer_bitstream_standard(bitstream)
    frequency_info = select_random_dtv_country_frequencies(country_name)
    matching_profiles = [
        profile
        for profile in frequency_info.get("profiles", [])
        if _normalize_dtv_standard(profile.get("standard")) == standard
    ]
    if not matching_profiles:
        raise ValueError(
            f"国家 {frequency_info.get('country')} 未配置与 bitstream 匹配的制式: {standard}"
        )

    profile = matching_profiles[0]
    selected_channels = profile.get("selected_channels", {})
    if not all(band in selected_channels for band in ("low", "mid", "high")):
        raise ValueError(f"profile {profile.get('profile')} 未生成完整的低中高频点")

    result = {}
    for band_name in ("low", "mid", "high"):
        selected_channel = selected_channels[band_name]
        channel_bitstream = deepcopy(bitstream)
        channel_bitstream.update({
            "step_khz": selected_channel["step_khz"],
            "bandwidth": selected_channel["bandwidth"],
            "handler": selected_channel["handler"],
        })
        channel_bitstream["freq"] = str(selected_channel["freq"])
        channel_bitstream["standard"] = profile.get("standard")
        channel_bitstream["country_profile"] = profile.get("profile")

        bandwidth = selected_channel["bandwidth"]
        if standard == "DVB-T":
            par_xtra1 = channel_bitstream.get(
                "ParXtra1", selected_channel["ParXtra1"]
            )
            par_xtra1 = (
                int(par_xtra1, 0) if isinstance(par_xtra1, str) else int(par_xtra1)
            )
            channel_bitstream.setdefault("ModType", 9)
            channel_bitstream["ParXtra1"] = (
                par_xtra1 & ~0x0F
            ) | _DVBT_BANDWIDTH_BITS[bandwidth]
        elif standard == "ISDB-T":
            par_xtra0 = channel_bitstream.get(
                "ParXtra0", selected_channel["ParXtra0"]
            )
            par_xtra0 = (
                int(par_xtra0, 0) if isinstance(par_xtra0, str) else int(par_xtra0)
            )
            channel_bitstream.setdefault("ModType", 12)
            channel_bitstream["ParXtra0"] = (
                par_xtra0 & ~0xF0
            ) | _ISDBT_BANDWIDTH_BITS[bandwidth]
        elif standard == "DVB-T2":
            try:
                channel_bitstream["Bandwidth"] = _DVBT2_BANDWIDTH_CODES[bandwidth]
            except KeyError as exc:
                raise ValueError(f"DVB-T2 不支持的带宽: {bandwidth}MHz") from exc
            channel_bitstream["Frequency"] = int(selected_channel["freq"]) * 1000

        result[band_name] = channel_bitstream

    return result


if __name__ == "__main__":
    bit = read_yaml_file(f"{working_dir}/config/bitstream/bitstream.yaml")
    print(build_country_dtv_bitstreams("荷兰", bit["eu"]["ANTENNA_low"]))
    # white_name_upper = "SMARTTECH_4K_ATV5S"
    # match = re.search(r"ATV([235])(?:_?\w+)?$", white_name_upper)
    # print(match.group(1))
