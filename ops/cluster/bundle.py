"""Export a credential-free set of local images for the matching Linux target."""
import argparse
import hashlib
import json
import subprocess
import tarfile
from pathlib import Path


def config_ids(archive, images, arch):
    """Classic Docker stores use config IDs even when exported from a containerd image store."""
    with tarfile.open(archive) as tar:
        if "index.json" not in tar.getnames():
            return images.copy()

        def config_id(digest):
            name = "blobs/" + digest.replace(":", "/")
            if name not in tar.getnames():
                # A classic source may already identify the image by its config.
                raise ValueError("Image ID missing from export")
            data = json.load(tar.extractfile(name))
            if "manifests" in data:
                candidates = [m["digest"] for m in data["manifests"]
                              if m.get("platform", {}).get("architecture") == arch
                              and m["platform"].get("os") == "linux"]
                if len(candidates) != 1:
                    raise ValueError("Expected one image for target platform")
                return config_id(candidates[0])
            if "config" in data and "layers" in data:
                return config_id(data["config"]["digest"])
            if data.get("architecture") != arch or data.get("os") != "linux":
                raise ValueError("Unexpected platform in exported image")
            return digest

        return {role: config_id(image) for role, image in images.items()}


def export(directory, references, arch):
    images = {}
    for role, ref in references.items():
        raw = subprocess.check_output(["docker", "image", "inspect", "--format",
                                       "{{.Id}} {{.Os}}/{{.Architecture}}", "--", ref], text=True)
        identity, platform = raw.strip().split()
        if platform != "linux/" + arch:
            raise ValueError(f"{role} has platform {platform}, expected linux/{arch}")
        images[role] = identity
    directory.mkdir(parents=True, exist_ok=False)
    archive = directory / "images.tar"
    # Export by ID so loading the bundle does not retag existing deployments.
    subprocess.run(["docker", "image", "save", "-o", str(archive), *sorted(set(images.values()))], check=True)
    lock = directory / "images.json"
    manifest = dict(arch=arch, images=images, configs=config_ids(archive, images, arch))
    lock.write_text(json.dumps(manifest, sort_keys=True, indent=2), encoding="utf-8")
    checksums = []
    for path in (archive, lock):
        with path.open("rb") as source:
            checksums.append(f"{hashlib.file_digest(source, 'sha256').hexdigest()}  {path.name}\n")
    (directory / "SHA256SUMS").write_text("".join(checksums), encoding="ascii", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--arch", choices=["amd64", "arm64"], required=True)
    for role in ("runtime", "db", "edge", "sandbox"):
        parser.add_argument("--" + role, required=True)
    args = parser.parse_args()
    export(args.output, {r: getattr(args, r) for r in ("runtime", "db", "edge", "sandbox")}, args.arch)
