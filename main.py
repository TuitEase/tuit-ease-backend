
def lengthOfLastWord(s: str) -> int:
        modify = s.strip().split(" ")
        last_word = modify[-1]
        print(f"the last word is {last_word}: lenght: {len(last_word)}")
if __name__ == "__main__":
    result = lengthOfLastWord(s="   fly me   to   the moon  ")
    print(result) 

