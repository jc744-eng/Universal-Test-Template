"""GPU generation adapter. Case validation and pytest rendering belong to the template."""
from .service import check, sha
from utt.project_cases import decode, render, task


def generate(gpu, text, settings, seed, begin):
    tok, torch = gpu.tokenizer, gpu.torch
    prompt = tok.apply_chat_template([{"role":"user","content":text}], tokenize=False, add_generation_prompt=True)
    inputs = tok(prompt,return_tensors="pt",add_special_tokens=False).to(gpu.dev)
    n = inputs["input_ids"].shape[1]
    limit = settings["max_tokens"]
    check(n+limit <= gpu.net.config.max_position_embeddings, "context")
    measured = gpu.memory_guard(torch.cuda, gpu.dev, n+limit)
    torch.manual_seed(seed)
    with torch.inference_mode():
        begin()
        ids = gpu.net.generate(**inputs, do_sample=True, temperature=settings["temperature"],
                               top_k=0, top_p=1.0, num_beams=1, num_return_sequences=1,
                               max_new_tokens=limit, return_dict_in_generate=False)
    torch.cuda.synchronize()
    check(ids.device == gpu.dev and ids.shape[0] == 1 and n < ids.shape[1] <= n+limit
          and torch.equal(ids[0,:n], inputs["input_ids"][0]), "generation")
    values = ids[0,n:].tolist()
    raw = tok.decode(values,skip_special_tokens=True)
    return raw, dict(raw_text=raw, raw_ids=values, input_tokens=n, output_tokens=len(values),
                     rendered_sha256=sha(prompt), memory=measured, seed=seed,
                     temperature=settings["temperature"], max_new_tokens=limit, do_sample=True)
