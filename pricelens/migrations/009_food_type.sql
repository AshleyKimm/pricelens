-- Food type quiz result (foodtype.py): a four-letter code like 'VRHE', shown as a tag on the profile picture.
-- NULL = hasn't taken the quiz (or took it off their profile).
ALTER TABLE users ADD COLUMN food_type TEXT CHECK (food_type IS NULL OR length(food_type) = 4);
