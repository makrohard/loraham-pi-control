# Names vulture reports at 100 % confidence that stay on purpose (CI: the "Vulture" step of ci.yml).
# A new hit is removed, or named here with its reason. Bare names: vulture counts each as a use.
point         # the test seams service_maintenance._op_seam and source_fs.race_seam: tests patch them and read it
loglevel      # testlab/tests/hardware/test_peer.py: fake RNS.Reticulum keeps the real keyword
max_hops      # same file: fake Transport.get_path_table keeps the real keyword
storagepath   # same file: fake LXMF.LXMRouter keeps the real keyword
follow_symlinks  # demo/lhpc_demo/shims.py: os.link's stand-in in the browser keeps the real keyword, runtime_fs passes it
headless_box  # testlab/tests/release/test_release_verify.py: a fixture requested for its side effect
