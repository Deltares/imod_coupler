import argparse
import io
import shutil
import tempfile
import urllib.request
import zipfile

def download_metaswap(version: str, output_dir: str) -> None:
    tempdir = tempfile.mkdtemp()
    url = f"https://github.com/Deltares/MetaSWAP/releases/download/{version}/msw_{version}_win64.zip"
    zipfile.ZipFile(io.BytesIO(urllib.request.urlopen(url).read())).extractall(tempdir)
    shutil.move(tempdir + f"/msw_{version}_win64/bin/", output_dir)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Download MetaSWAP binaries.")
    parser.add_argument("version", help="MetaSWAP version to download (e.g. v9")
    parser.add_argument("output_dir", help="Directory to place the downloaded binaries")
    args = parser.parse_args()
    download_metaswap(args.version, args.output_dir)
