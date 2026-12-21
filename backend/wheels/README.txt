Vendored CPython 3.11 manylinux x86_64 wheels for offline Docker builds.
Refresh with:

python3 -m pip download -r requirements.txt -d wheels \
  --python-version 3.11 \
  --platform manylinux_2_17_x86_64 \
  --platform manylinux2014_x86_64 \
  --platform manylinux_2_28_x86_64 \
  --implementation cp --abi cp311 --abi abi3 --abi none \
  --only-binary=:all:
