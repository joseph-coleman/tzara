---
Title: data_analysis.md
Created: 2026-09-28T00:27:05-05:00
Tags: 
GenerateMetadata: false
---

# Mauna Loa Volcano

The following file was uploaded while editing this page, so the embeded file is sort of an attachment.

![[co2_mm_mlo.csv]] 


```jupyter
import pandas as pd
import matplotlib.pyplot as plt

df = pd.read_csv("co2_mm_mlo.csv", comment="#")
df = df[df["average"] > 0]  # older rows use -99.99 for missing months
plt.plot(df["decimal date"], df["average"], lw=1)
plt.xlabel("Year"); plt.ylabel("CO₂ (ppm)")
plt.title("Mauna Loa monthly mean CO₂")
plt.show()
```