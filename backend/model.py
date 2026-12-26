from transformers import GPT2Tokenizer, GPT2ForSequenceClassification
import torch
import pandas as pd

tokenizer = GPT2Tokenizer.from_pretrained('gpt2-medium')
model = GPT2ForSequenceClassification.from_pretrained(
    "openai-community/gpt2",
    num_labels=2,
)
tokenizer.pad_token = tokenizer.eos_token
model.config.pad_token_id = tokenizer.pad_token_id

custom_state_dict = torch.load("scam_detection.pth", map_location="cpu")
model.load_state_dict(custom_state_dict)
model.eval()

def tokenization(text):
	return torch.tensor(tokenizer.encode(text))
def classification(enc):
	with torch.no_grad():
		pred=model(enc.unsqueeze(0))
		predictions = torch.argmax(pred.logits, dim=1)
		return predictions
