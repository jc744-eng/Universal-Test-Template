"""v3.3 环境检查 CLI：显示工具链版本、缺失建议与首次使用引导；不安装任何系统软件。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="检查 Universal Test Template v3.5.0 运行环境（只读，不安装工具）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    from backend.system_service import environment_health

    report = environment_health()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"总体状态：{'通过' if report['overall_ok'] else '存在阻塞项'}")
        print(f"模板：v{report['template_version']} · {report['template_dir']}")
        print(f"数据目录：{report['data_dir']}")
        print(f"默认端口：{report['default_port']}（{'被占用' if not next(c for c in report['checks'] if c['name']=='port')['ok'] else '可用'}）")
        print("检查项：")
        for item in report["checks"]:
            mark = "OK" if item["ok"] else ("WARN" if item["severity"] == "warning" else "FAIL")
            print(f"  [{mark}] {item['label']}：{item['detail']}")
        print("工具版本：")
        for name, version in report["tool_versions"].items():
            print(f"  - {name}: {version}")
        if report["missing_tools"]:
            print("缺失/未检测到的可选工具与建议（不会自动安装）：")
            for item in report["tool_suggestions"]:
                print(f"  - {item['tool']}: {item['suggestion']}")
        for warning in report["warnings"]:
            print(f"提示：{warning}")
        print("首次使用：")
        for index, step in enumerate(report["first_run_steps"], 1):
            print(f"  {index}. {step}")
        print(f"安全提示：{report['security_notice']}")
        print(f"模型验证：{report['real_connectivity_note']}")
    return 0 if report["overall_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
