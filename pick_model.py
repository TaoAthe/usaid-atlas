"""
USAID Atlas - model picker (console version; the app has the same picker in its settings).

  python pick_model.py            choose models for summaries and the Ask box
  python pick_model.py --list     just list what's available
"""
import sys
from llm import list_models, load_config, save_config


def main():
    cfg = load_config()
    models = [m for m in list_models(cfg)]
    usable = [m for m in models if m["ref"]]
    for m in models:
        if not m["ref"]:
            print("  !", m["name"])
    print("\nAvailable models:")
    for i, m in enumerate(usable, 1):
        size = f"{m.get('size_gb')} GB" if m.get("size_gb") else ""
        print(f"  {i:2}. {m['ref']:45} {m['where']:7} {size}")
    print(f"\nCurrent: summary = {cfg['models']['summary']}   ask = {cfg['models']['ask']}")
    print(f"Embeddings (fixed): {cfg['embed_model']}")
    if "--list" in sys.argv:
        return
    for task in ("summary", "ask"):
        pick = input(f"\nNumber for the {task} model (Enter keeps current): ").strip()
        if pick.isdigit() and 1 <= int(pick) <= len(usable):
            cfg["models"][task] = usable[int(pick) - 1]["ref"]
    save_config(cfg)
    print(f"\nSaved: summary = {cfg['models']['summary']}   ask = {cfg['models']['ask']}")


if __name__ == "__main__":
    main()
