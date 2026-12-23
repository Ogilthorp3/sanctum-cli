"""The exact files of the local models: 1 revision, and the size and SHA-256 of each file.

A model is several gigabytes from a site where its owner can change the files at any time. With
these pins every Mac gets the same files, and a changed or damaged file stops the install.

Another revision or model: ``python3 tools/pin_model.py REPO REVISION`` prints the lines.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class File:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Model:
    repo: str
    revision: str
    files: tuple[File, ...]

    @property
    def size(self) -> int:
        return sum(file.size for file in self.files)


_PINNED = (
    Model(
        "Duckets/Arete-27B-MLX-4bit",
        "293fc048f8be16adfc006d8918a52bc5c4a66e6e",
        (
            File("README.md", 1_760, "9d7b3aa7cc05049171e970af3bbc4e18e648b6585076414b718dcb54c68b9cf9"),
            File("chat_template.jinja", 7_756, "a4aee8afcf2e0711942cf848899be66016f8d14a889ff9ede07bca099c28f715"),
            File("config.json", 4_399, "49273fc4415541a0b888f295205c3073f6b3fa06fef08fb97276953feb86968f"),
            File("generation_config.json", 244, "303aba891d66ab63908a7b3cc9163bcb835fdf8b9f6301c73216f3f1eb3992dd"),
            File("model-00001-of-00003.safetensors", 5_343_270_272, "639adae52f884b2e0a7874fab9dd50e0530a3d1b7cc9e3b7556ff60f1e83aabd"),
            File("model-00002-of-00003.safetensors", 5_354_187_035, "27c754b6d32ae5d98555f56b256b022228b365c2f166b47e50c24a28f6a446d2"),
            File("model-00003-of-00003.safetensors", 5_357_089_022, "b35ffbf02f08ccc1bd8fa997ec71438027569ff174bb4762284c8a7b80dc9163"),
            File("model.safetensors.index.json", 209_549, "795655ad1096c7041df4d536541b881ca21a9b66ce84a59daf81ae329aee1cde"),
            File("preprocessor_config.json", 390, "27225450ac9c6529872ee1924fcb0962ff5634834f817040f444118116f4e516"),
            File("processor_config.json", 1_300, "14932921ca485d458a04dafd8069fbb0a4505622a48208d19ed247115801385b"),
            File("tokenizer.json", 19_989_343, "87a7830d63fcf43bf241c3c5242e96e62dd3fdc29224ca26fed8ea333db72de4"),
            File("tokenizer_config.json", 1_139, "e98f1901ac6f0adff67b1d540bfa0c36ac1a0cf59eb72ed78146ef89aafa1182"),
            File("video_preprocessor_config.json", 385, "7768af27c1fafa9cc9011c1dc20067e03f8915e03b63504550e11d5066986d13"),
            File("vocab.json", 6_722_759, "ce99b4cb2983d118806ce0a8b777a35b093e2000a503ebde25853284c9dfa003"),
        ),
    ),
    Model(
        "mlx-community/Qwen3.5-9B-4bit",
        "8b2b98c00a6b4d291155e4890773ca8f769aee53",
        (
            File("README.md", 666, "1407e3e3337063c280b2fe1a63724908a5051cfbf26cd8b98f247432b0382537"),
            File("chat_template.jinja", 7_756, "a4aee8afcf2e0711942cf848899be66016f8d14a889ff9ede07bca099c28f715"),
            File("config.json", 3_331, "a96942cb6a8a1d3f1d17514d81a1925d04362a6a3233b389d13012211baaa9f8"),
            File("model-00001-of-00002.safetensors", 5_349_771_222, "a68b87558c6ef43f74c2bd63ce7e9092ceddc3101f3def0030774bae5f42aadd"),
            File("model-00002-of-00002.safetensors", 600_449_850, "b0a770bf8469c7f3f18756a0e0283f1c1174344a83e059a4e483f6af4907352d"),
            File("model.safetensors.index.json", 123_592, "dd023913fb87cfdae27fb11dcf695117c925833796ccac3c64117d6652d8ff1e"),
            File("preprocessor_config.json", 390, "27225450ac9c6529872ee1924fcb0962ff5634834f817040f444118116f4e516"),
            File("processor_config.json", 1_300, "14932921ca485d458a04dafd8069fbb0a4505622a48208d19ed247115801385b"),
            File("tokenizer.json", 19_989_343, "87a7830d63fcf43bf241c3c5242e96e62dd3fdc29224ca26fed8ea333db72de4"),
            File("tokenizer_config.json", 1_139, "e98f1901ac6f0adff67b1d540bfa0c36ac1a0cf59eb72ed78146ef89aafa1182"),
            File("video_preprocessor_config.json", 385, "7768af27c1fafa9cc9011c1dc20067e03f8915e03b63504550e11d5066986d13"),
            File("vocab.json", 6_722_759, "ce99b4cb2983d118806ce0a8b777a35b093e2000a503ebde25853284c9dfa003"),
        ),
    ),

)
MODELS = {model.repo: model for model in _PINNED}
