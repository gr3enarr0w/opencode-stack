# Skill data provenance

| Purpose | Pinned source | Terms and use |
| --- | --- | --- |
| Training | [SkillRet](https://huggingface.co/datasets/ThakiCloud/SKILLRET/tree/6583d7d2ed07644d0fb8938ed8178f3a7dc42a12) | Apache-2.0 dataset card. Only the train queries, skills and relevance judgments are imported. |
| Evaluation only | [SkillRouter](https://github.com/zhengyanzhao1997/SkillRouter/tree/2f0c69fe6786bfee6312a1ab5d5f69abdc6bd245) | [MIT repository license](../SkillRouter/LICENSE). Keep the query set separate. |
| Evaluation only | [R3-Skill](https://github.com/Tencent/R3-Skill/tree/57d9285969cc293832c71ecbe42a75ac416bef93) | [Apache-2.0 with third-party exceptions](https://github.com/Tencent/R3-Skill/blob/57d9285969cc293832c71ecbe42a75ac416bef93/LICENSE). Reserve test queries and skill pool for independent evaluation. |

The importer verifies SHA-256 digests before reading data. It uses names for family checks and IDs for relevance. Multiple positive judgments become a provisional complementary set. These labels indicate relevance and do not prove that the workflows can execute together. Review combinations before using them as compatibility supervision. Upstream skill files are data and must never be executed by the importer.

Use the [build instructions](../../docs/how-to/skill-dataset.md) for the local splits. The small synthetic controls are authored for this project. The two external evaluation suites are excluded from export. Before independent evaluation, check their tasks and skill families for overlap with the chosen training corpus and document exclusions. A repository license alone does not establish terms for all embedded third-party material.
